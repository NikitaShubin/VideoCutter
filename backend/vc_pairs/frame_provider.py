"""Провайдер кадров видео на сервере.

Отдаёт JPEG-кадр по индексу из файла на диске (original или visualization).

Движок — PyAV (FFmpeg). Индекс строится **одним проходом demux+decode**:
число демукс-пакетов не равно числу кадров, если в записи есть битые
access unit (пакет без картинки). Адресуем кадры по display-порядку успешно
декодированных PTS (``visible_pts``) — это и таймлайн, и то, что реально
видит пользователь; битые пакеты просто пропускаются, не сдвигая индексы.
Среди ключевых кадров (I-кадров) строится индекс границ GOP в видимом
пространстве, чтобы декодировать только кадры внутри одной группы.

Почему так: у H.264 не-ключевой кадр доступен только через декодирование
всей цепочки от ближайшего I-кадра. Один „холодный" запрос к середине GOP
требует декода всей группы (у crowd-подобных файлов GOP ~ 250 кадров,
1080p → 1.5–2 c — это и был источник «тормозов» при перемотке). Решение —
декодировать GOP один раз целиком, кэшировать её кадры в памяти (JPEG,
по ключу (GOP, quality, scale)) и префетчить соседние группы в фоне:

  * кэш JPEG-кадров группы (LRU, лимиты: ``CACHE_GOPS`` групп и
    ``CACHE_MB`` суммарного байтового объёма) — раскоды малы (~0.1-0.3 МБ/
    кадр), поэтому даже огромные группы (crowd 250 кадров ≈ 1.5 ГБ BGR, но
    ~40 МБ JPEG) вмещаются в отведённую память, и обратная перемотка идёт
    из памяти, а не передикодированием;
  * прогрессивная отдача: кадр уходит клиенту сразу после его энкода,
    остальные кадры группы дозаполняются тем же декодом;
  * фоновый префетч соседних GOP при обращении к g — по ходу
    подтверждённого обхода (два подряд шага одного знака): вперёд
    g+1 … g+PREFETCH_AHEAD, назад зеркально; без направления — вперёд;
  * декод групп параллелен по ядрам (пул от ``os.cpu_count()``,
    регулируется env ``VC_DECODE_CORES``); одновременных декодов строго
    ``DECODE_CORES`` (транзиентный BGR ~127 МБ/группа у 1600×1200);
  * точный seek к PTS ключевого кадра (без ``-1``: при захвате цели на
    самом I-кадре декодируется 1 кадр).
"""

from __future__ import annotations

import array
import bisect
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

import av
import cv2

# --- Конфигурация: автотюн под железо, явный env всегда побеждает ---
def _host_resources() -> tuple:
    """(ncpu, ram_mb): квота cgroup v2/v1, иначе хост; фолбэк (4, 4096).

    Только stdlib, никогда не бросает исключения — на сбоях детекта
    возвращаются безопасные значения, а не падение импорта.
    """
    ncpu = os.cpu_count() or 4
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:
            quota, period = f.read().split()
            if quota != "max":
                ncpu = max(1, int(int(quota) / int(period)))
    except (OSError, ValueError):
        try:
            with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us") as f:
                quota = int(f.read().strip())
            with open("/sys/fs/cgroup/cpu/cpu.cfs_period_us") as f:
                period = int(f.read().strip())
            if quota > 0:
                ncpu = max(1, quota // period)
        except (OSError, ValueError):
            pass
    ram_mb = 4096
    try:
        with open("/sys/fs/cgroup/memory.max") as f:
            v = f.read().strip()
            if v != "max" and int(v) < (1 << 60):
                ram_mb = max(256, int(v) // (1 << 20))
            else:
                raise ValueError("no cgroup memory limit")
    except (OSError, ValueError):
        try:
            with open("/sys/fs/cgroup/memory/memory.limit_in_bytes") as f:
                v = int(f.read().strip())
            if v < (1 << 60):
                ram_mb = max(256, v // (1 << 20))
            else:
                raise ValueError("no cgroup memory limit")
        except (OSError, ValueError):
            try:
                with open("/proc/meminfo") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            ram_mb = max(256, int(line.split()[1]) // 1024)
                            break
            except (OSError, ValueError, IndexError):
                pass
    return ncpu, ram_mb


def _auto_tune(ncpu: int, ram_mb: int) -> dict:
    """Стартовые лимиты под железо (чистая функция — тестируется без железа).

    Всё относительно ресурсов, никаких абсолютных констант: ядра не
    резервируются — вместо резерва приоритет понижается nice (см.
    priority.py), так что системные задачи получают процессор первыми,
    а свободные ядра достаются декодированию; кэш — ~1/6 RAM в клампе
    256 МБ..4 ГБ (q78-GOP ~40МБ, q95 ~100МБ — окно 39 GOP требует
    гигабайты); счётный предохранитель растёт вместе с байтами.
    """
    decode = max(2, int(ncpu))
    prefetch = max(1, decode // 3)
    cache_mb = min(4096, max(256, int(ram_mb) // 6))
    cache_gops = max(8, cache_mb // 32)
    return {"decode_cores": decode, "prefetch_workers": prefetch,
            "cache_mb": cache_mb, "cache_gops": cache_gops}


_NCPU, _RAM_MB = _host_resources()
_AUTO = _auto_tune(_NCPU, _RAM_MB)
_TUNE_SOURCE: dict = {}


def _env_or_auto(var: str, auto_val: int) -> int:
    """Явный env бьёт автотюн; источник запоминаем для /api/v1/cache."""
    raw = os.environ.get(var)
    if raw is None or raw == "":
        _TUNE_SOURCE[var] = "auto"
        return auto_val
    _TUNE_SOURCE[var] = "env"
    return int(raw)


# Одновременных декодов GOP. Для 1080p-кадра транзиентно ~6 МБ BGR + накопленный
# JPEG группы; BGR реально держится один кадр (put кодирует сразу), вес —
# JPEG-словарь (~40 МБ на GOP-259), поэтому ширина безопасна в пределах RAM.
DECODE_CORES = _env_or_auto("VC_DECODE_CORES", _AUTO["decode_cores"])
PREFETCH_AHEAD = int(os.environ.get("VC_PREFETCH_AHEAD") or 3)
# Пауза спроса (с): цепочный префетч продолжается, только пока кадры реально
# запрашивают (get_frame не старше N секунд). Иначе после паузы пул декодировал
# бы файл до конца — «все ядра и не останавливается».
PREFETCH_IDLE_S = float(os.environ.get("VC_PREFETCH_IDLE_S") or 5.0)
CACHE_MB = _env_or_auto("VC_GOP_CACHE_MB", _AUTO["cache_mb"])
CACHE_GOPS = _env_or_auto("VC_GOP_CACHE_GOPS", _AUTO["cache_gops"])
JPEG_QUALITY = int(os.environ.get("VC_JPEG_QUALITY") or 78)
# Масштаб кадров по умолчанию (1.0 = оригинал); фронтенд обычно передаёт свой.
FRAME_SCALE = float(os.environ.get("VC_FRAME_SCALE") or 1.0)

# Допустимые диапазоны per-request параметров (качество JPEG и масштаб).
QUALITY_MIN, QUALITY_MAX = 20, 95
SCALE_MIN, SCALE_MAX = 0.05, 1.0

_DECODE_POOL = ThreadPoolExecutor(max_workers=DECODE_CORES)
# Отдельный пул префетча: у общего пула FIFO-очередь, и пачка спекулятивных
# декодов подпирала бы demand-декод текущего GOP (на GOP-259 это секунды
# заморозки на каждой холодной границе). Спрос — в общем пуле, спекуляция —
# в своём (автотюн: ~1/3 декод-воркеров): прогрев идёт, спросу не мешает.
PREFETCH_WORKERS = _env_or_auto("VC_PREFETCH_WORKERS", _AUTO["prefetch_workers"])
_PREFETCH_POOL = ThreadPoolExecutor(max_workers=max(1, PREFETCH_WORKERS))
# Параллельных demand-декодов на один провайдер (честность между задачами:
# скраб одного юзера (8-wide) не душит одиночный кадр другого в общем FIFO
# пула; co-waiters одной GOP едут бесплатно на том же декоде).
# Блокирует HTTP-поток (gthread), не пул: чужие декоды идут своим чередом.
# HTTP-потоков (VC_WEB_THREADS) должно хватать с запасом поверх суммы кэпов.
DEMAND_PER_PROVIDER = _env_or_auto(
    "VC_DEMAND_PER_PROVIDER", max(2, DECODE_CORES // 4))
# Верхний предел ожидания demand-слота: дольше — одиночный декод
# через _read_one (медленный кадр вместо вечного виса).
DEMAND_SLOT_TIMEOUT = 60.0
# Страховка по памяти: потоков декода не больше, чем DECODE_CORES, т.к. вся
# работа идёт через пул; транзиент на 1080p-группу ~6 МБ BGR + JPEG группы.
_HEAVY = threading.BoundedSemaphore(DECODE_CORES)
logging.getLogger(__name__).info(
    "autotune ncpu=%d ram_mb=%d decode=%d prefetch=%d cache=%dMB/%dgops "
    "source=%s", _NCPU, _RAM_MB, DECODE_CORES, PREFETCH_WORKERS,
    CACHE_MB, CACHE_GOPS, dict(_TUNE_SOURCE))


class _ByteBudget:
    """Отслеживание потребления BGR-памяти: транзит (в декоде) + кэш.

    Декодированные кадры крупные: 1600×1200 BGR → 5.8 МБ/кадр, GOP из 22
    кадров ≈ 127 МБ.  ``reserve()`` **не блокирует** — конкуренция за пул
    (``_HEAVY`` / ``DECODE_CORES``) уже ограничивает число одновременных
    декодов; здесь мы считаем байты, чтобы при попадании в кэш (land)
    вытеснять старьё при переполнении ``CACHE_GOPS`` / ``CACHE_MB``.
    """

    def __init__(self, limit_bytes: int) -> None:
        self._limit = max(int(limit_bytes), 1)
        self._transient = 0  # байты в декодируемых GOP (не блокирует)
        self._cached = 0     # байты в кэше
        self._cond = threading.Condition()

    def cached_bytes(self) -> int:
        with self._cond:
            return self._cached

    def pressured(self, frac: float = 0.8) -> bool:
        """Давление памяти: (кэш + транзит) выше доли лимита.

        Советующий флаг для admission-контроля префетча: спекулятивные
        декоды не должны вытеснять demand-GOP (LRU-thrash на больших GOP).
        """
        with self._cond:
            return (self._cached + self._transient) > self._limit * frac

    def set_limit(self, nbytes: int) -> None:
        """Новый байтовый лимит (runtime-перенастройка кэша).

        Уже приземлённый кэш под новый лимит подгоняет вызывающий
        (``_evict_global``); транзитные декоды дорабатывают как есть.
        """
        with self._cond:
            self._limit = max(int(nbytes), 1)

    def reserve(self, nbytes: int) -> None:
        """Зафиксировать резерв под декод GOP.  Не блокирует — задача
        запускается немедленно; конкуренция идёт через ``_HEAVY``."""
        with self._cond:
            self._transient += min(nbytes, self._limit)

    def land_in_cache(self, reserved: int, actual: int) -> None:
        """Резерв «переезжает» из транзита в кэш."""
        with self._cond:
            self._transient = max(0, self._transient - reserved)
            self._cached += actual
            self._cond.notify_all()

    def release(self, reserved: int) -> None:
        """Отменить резерв (GOP не попала в кэш: ошибка/пусто)."""
        with self._cond:
            self._transient = max(0, self._transient - reserved)
            self._cond.notify_all()

    def evict_cached(self, nbytes: int) -> None:
        """Снять с кэша байты уже вытесненной GOP."""
        with self._cond:
            self._cached = max(0, self._cached - nbytes)
            self._cond.notify_all()


_BUDGET = _ByteBudget(CACHE_MB << 20)

# Кэш собранных индексов: построение делает полный проход декода (на 1600×1200
# ~15 c), поэтому повторное создание провайдера не должно декодировать файл
# заново. Ключ — (абсолютный путь, размер, mtime_ns): при замене файла ключ
# меняется и индекс пересобирается.
_INDEX_CACHE: "OrderedDict[tuple, _Index]" = OrderedDict()
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE_MAX = int(os.environ.get("VC_INDEX_CACHE") or 16)


# Версия формата дискового кэша индексов: v3 = v2 + флаг недостоверных
# меток (pts_unreliable): перестройка один раз, дальше — чтение.
_INDEX_CACHE_VERSION = 3


def _frame_cache_dir() -> str:
    """Каталог дискового кэша индексов (переживает рестарт процесса)."""
    d = os.environ.get("VC_FRAMECACHE_DIR")
    if d:
        return d
    root = os.environ.get("VC_WORKSPACE_ROOT")
    if root:
        return os.path.join(root, ".framecache")
    return os.path.join(tempfile.gettempdir(), "vc_framecache")


_FRAME_CACHE_DIR = _frame_cache_dir()


def _cache_key(path: str) -> str:
    return hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest() + ".json"


def _probe_start_offset_us(path: str) -> int:
    """Сдвиг шкалы PTS файла в мкс (0 — шкала уже от нуля/неизвестна).

    Контейнеры вроде MPEG-PS/FLV хранят сырой PTS от ненулевого start_time,
    а ffmpeg/OpenCV показывают время минус start_time. Разность шкал
    сдвигала все границы экспорта (тихо или с ошибкой сверки).
    Лёгкий open без декода.
    """
    try:
        cont = av.open(path)
    except Exception:
        return 0
    try:
        streams = cont.streams.video
        stream = streams[0] if streams else None
        cst = getattr(cont, "start_time", None)
        if cst is not None:
            try:
                return int(cst)
            except (TypeError, ValueError):
                pass
        if stream is not None:
            sst = stream.start_time
            if sst is not None:
                return round(sst * float(stream.time_base) * 1e6)
    except Exception:
        pass
    finally:
        try:
            cont.close()
        except Exception:
            pass
    return 0


def _cache_load(path: str, size, mtime_ns):
    """Читает кэш видимых PTS, если он соответствует текущей версии файла."""
    if size is None:
        return None
    try:
        with open(os.path.join(_FRAME_CACHE_DIR, _cache_key(path)),
                  "r", encoding="utf-8") as f:
            data = json.load(f)
        if (data.get("path") != os.path.abspath(path)
                or data.get("size") != size
                or data.get("mtime_ns") != mtime_ns
                or data.get("v", 1) != _INDEX_CACHE_VERSION):
            # v<2: до нормализации шкалы/сортировки/посадки seek'а —
            # такие индексы дырявые/сдвинутые, только пересборка.
            return None
        offset = data.get("start_offset_us")
        if offset is None:
            # Кэш до нормализации шкалы: сдвиг доберём лёгким open
            # (пересборка индекса на десятки секунд здесь не нужна).
            offset = _probe_start_offset_us(path)
        return (int(data["packet_total"]),
                array.array("q", data["visible_pts"]),
                array.array("q", data["kf_pts"]),
                data.get("tb"), data.get("fps"),
                data.get("width"), data.get("height"),
                int(offset), data.get("pts_unreliable"))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _stream_params(path: str):
    """Параметры видеопотока без декода (tb, fps, width, height)."""
    try:
        cont = av.open(path)
    except Exception as e:
        raise ValueError(f"Ошибка открытия видеофайла: {path} ({e})")
    try:
        stream = cont.streams.video[0]
        rate = stream.average_rate
        return (stream.time_base, float(rate) if rate else 0.0,
                stream.codec_context.width, stream.codec_context.height)
    finally:
        cont.close()


def _cache_save(path: str, size, mtime_ns, packet_total, visible, kf_us,
                tb=None, fps: float = 0.0, width: int = 0,
                height: int = 0, start_offset_us: int = 0,
                pts_unreliable: bool = False) -> None:
    """Best-effort запись кэша (атомарно через .tmp)."""
    if size is None:
        return
    try:
        os.makedirs(_FRAME_CACHE_DIR, exist_ok=True)
        cp = os.path.join(_FRAME_CACHE_DIR, _cache_key(path))
        with open(cp + ".tmp", "w", encoding="utf-8") as f:
            json.dump({
                "path": os.path.abspath(path),
                "size": size,
                "mtime_ns": mtime_ns,
                "packet_total": packet_total,
                "visible_pts": list(visible),
                "kf_pts": list(kf_us),
                "tb": str(tb) if tb is not None else None,
                "fps": fps,
                "width": width,
                "height": height,
                "start_offset_us": int(start_offset_us),
                "pts_unreliable": bool(pts_unreliable),
                "v": _INDEX_CACHE_VERSION,
            }, f, separators=(",", ":"))
        os.replace(cp + ".tmp", cp)
    except OSError:
        pass


def _make_bounds(visible, kf_us) -> List[int]:
    """Границы GOP (в видимых индексах) по PTS ключевых кадров.

    Ключевой пакет мог быть битым — тогда граница указывает на первый
    уцелевший кадр группы.
    """
    total = len(visible)
    if not total:
        return [0]
    kf_idx = sorted({bisect.bisect_left(visible, t) for t in kf_us})
    kf_idx = [b for b in kf_idx if 0 <= b < total]
    if not kf_idx or kf_idx[0] != 0:
        kf_idx = [0] + kf_idx
    if kf_idx[-1] != total:
        kf_idx.append(total)
    return kf_idx


# Порог «настоящего прыжка» в кадрах для детектора обхода. Приходит из
# пайплайна плеера (DRAIN_CAP=8 параллельных запросов): прибытие рваное,
# соседние кадры могут прийти не по порядку на ±глубину пайплайна.
# Мелкий рассинхрон (|шаг| <= порога, включая развороты) — НЕ разрыв:
# направление держится (гистерезис), поколение не двигается, веер в обе
# стороны покрывает неопределённость. Настоящий прыжок (> порога) сбрасывает
# направление и двигает поколение. Запас 4x от пайплайна; гигантские stride
# скоростного ревью (> порога) ведут себя как прыжки — безвредно (посадки
# изолированы, греть нечего).
_WALK_JUMP_STEP = 32


# Воркеров сегментной сборки индекса: формула + VC_INDEX_WORKERS-оверрайд.
# Декод CPU-bound (освобождает GIL), сегменты независимы (старт строго
# с ключевого кадра) — масштабируется почти линейно до ~8. Ядра не
# резервируем: приоритет понижен (priority.py), система получит CPU первой.
INDEX_WORKERS = _env_or_auto(
    "VC_INDEX_WORKERS", min(8, max(2, _NCPU)))


# Прогресс фоновой сборки индекса: abspath -> доля 0..1. Запись есть,
# только пока идёт сборка (по окончании/ошибке — pop): отсутствие записи
# означает «не строится». Доля честная, но грубая: фаза 1 (demux-скан)
# даёт 0..0.15 по байтам пакетов, фаза 2 (декод) — 0.15..1.0 по готовым
# сегментам. Тот же лок, что у _BG_INDEX_*.
_BG_INDEX_PROGRESS: "Dict[str, float]" = {}


def _report_index_progress(key: str, frac: float) -> None:
    with _BG_INDEX_LOCK:
        _BG_INDEX_PROGRESS[key] = min(1.0, max(0.0, frac))


def _clear_index_progress(key: str) -> None:
    with _BG_INDEX_LOCK:
        _BG_INDEX_PROGRESS.pop(key, None)


def index_progress(path: str) -> Optional[float]:
    """Доля готовности строящегося индекса (None — сборка не идёт)."""
    with _BG_INDEX_LOCK:
        return _BG_INDEX_PROGRESS.get(os.path.abspath(path))


def _scan_packets(path: str, progress=None):
    """Фаза 1 сборки индекса: быстрый demux-скан без декода.

    Возвращает (tb, fps, width, height, packet_total, kf_us,
    start_offset_us). Demux на порядки дешевле декода, поэтому предскан
    почти бесплатен, а даёт точные границы сегментов (по ключевым кадрам)
    для фазы 2. start_offset_us — сдвиг шкалы сырого PTS (start_time
    контейнера): движок внутри работает в сырой шкале, наружу
    (get_visible_pts) отдаёт нормализованную к нулю — ту, что видят
    ffmpeg-select и OpenCV.
    ``progress`` (опц.) — callable(доля 0..1) по байтам пакетов.
    """
    try:
        cont = av.open(path)
    except Exception as e:
        raise ValueError(f"Ошибка открытия видеофайла: {path} ({e})")
    try:
        stream = cont.streams.video[0]
        tb = stream.time_base
        width = stream.codec_context.width
        height = stream.codec_context.height
        rate = stream.average_rate
        fps = float(rate) if rate else 0.0
        packet_total = 0
        kf_us = array.array("q")
        try:
            total_bytes = os.path.getsize(path)
        except OSError:
            total_bytes = 0
        processed = 0
        last_report = 0.0
        cancel_key = os.path.abspath(path)
        cancel_gen = _cancel_gen(path)
        for pkt in cont.demux(stream):
            if pkt.pts is None:
                continue
            if _cancelled(cancel_key, cancel_gen):
                raise _DecodeCancelled(path)
            packet_total += 1
            processed += pkt.size or 0
            if progress is not None and total_bytes > 0:
                now = time.monotonic()
                if now - last_report >= 0.2:
                    progress(min(1.0, processed / total_bytes))
                    last_report = now
            if pkt.is_keyframe:
                t = pkt.pts * float(pkt.time_base or tb)
                kf_us.append(round(t * 1e6))
        # Сдвиг шкалы сырого PTS (start_time): тот же источник, что видит
        # ffmpeg (минус start_time), — контейнер уже открыт, без +1 open.
        offset_us = 0
        try:
            cst = getattr(cont, "start_time", None)
            if cst is not None:
                offset_us = int(cst)
            elif stream.start_time is not None:
                offset_us = round(
                    stream.start_time * float(tb) * 1e6)
        except Exception:
            offset_us = 0
    finally:
        cont.close()
    if progress is not None:
        progress(1.0)
    return tb, fps, width, height, packet_total, kf_us, offset_us


# Допуск посадки seek'а (с): первый пакет с pts позже цели более чем
# на это — промах. Корректный backward-seek встаёт на ключевой кадр НЕ
# позже цели, первый пакет — не позже неё же (B-пакеты — раньше).
_SEEK_LANDING_EPS_S = 0.005

# Сколько пакетов смотрим без pts, прежде чем сдаться и принять посадку.
_SEEK_PEEK_PACKETS = 32


def _demux_landed(cont, stream, tick, tb, fallbacks):
    """Demux с проверенной посадкой seek'а (генератор пакетов).

    Файлы со sparse seek-индексом (MPEG-PS/FLV) приземляют seek на GOP
    позже цели (доказано: +1 GOP и у PyAV, и у ffmpeg CLI) — молча
    терялись кадры индекса, показа и сингл-рида. Проверяем первый пакет
    с известным pts: позже цели — значит, пролетели; отступаем на
    предыдущий ключевой (fallbacks по убыванию, затем старт файла) и
    перечитываем. На точных файлах цена — peek нескольких пакетов (~0):
    посадка принимается с первой попытки. Последний fallback (старт
    файла) принимается всегда — раньше некуда.
    """
    tried = [tick]
    if tick is not None:
        for fb in fallbacks or []:
            if fb is not None and fb < tried[-1]:
                tried.append(fb)
        if not tried or tried[-1] != 0:
            # Последний шанс — старт файла (принимается всегда):
            # раньше начала некуда, дальше только полный промах.
            tried.append(0)
    eps_tick = max(1, int(_SEEK_LANDING_EPS_S / tb + 0.5))
    for step, t in enumerate(tried):
        last = step == len(tried) - 1
        if t is not None and t > 0:
            cont.seek(t, stream=stream, backward=True, any_frame=False)
        elif t == 0 and step > 0:
            cont.seek(0, stream=stream, backward=True, any_frame=False)
        # t is None (первый, старт файла): seek не нужен, demux с начала.
        buffered = []
        landed = True
        gen = cont.demux(stream)
        for _ in range(_SEEK_PEEK_PACKETS):
            try:
                pkt = next(gen)
            except StopIteration:
                break
            buffered.append(pkt)
            if pkt.pts is None:
                continue
            if not last and pkt.pts > t + eps_tick:
                landed = False
            break
        if landed:
            for pkt in buffered:
                yield pkt
            for pkt in gen:
                yield pkt
            return
    # Недостижимо: tried всегда непуст ([tick] + fallbacks + [0]), landed
    # сбрасывается в True на каждой итерации, а последняя попытка
    # (last=True) принимается всегда — выход только через return выше.
    return  # pragma: no cover - доказанная недостижимость, см. выше


def _decode_range(path: str, tb: float, start_us, end_us,
                  keep_from_us=None, fallback_us=None) -> list:
    """Декодить диапазон [start_us, end_us) в список видимых PTS (мкс).

    start_us=None — с начала файла (без seek'а); end_us=None — до конца
    (с хвостом декодера). keep_from_us — нижняя граница хранения
    (по умолчанию = start_us): при перекрытии сегментов seek идёт раньше
    (за leading B-кадрами open-GOP и их референсами), а хранится только
    своё — дубли перекрытия снимает слияние sort+dedupe. Границы —
    строго по ключевым кадрам (даёт фаза 1). N=1 без перекрытия побитово
    повторяет старый однопроходный скан.
    """
    out = []
    cont = av.open(path)
    cancel_key = os.path.abspath(path)
    cancel_gen = _cancel_gen(path)
    if keep_from_us is None:
        keep_from_us = start_us
    try:
        stream = cont.streams.video[0]
        tick = int((start_us / 1e6) / tb + 0.5) \
            if start_us is not None else None
        fb_tick = int((fallback_us / 1e6) / tb + 0.5) \
            if fallback_us is not None else None
        end_tick = int((end_us / 1e6) / tb + 0.5) \
            if end_us is not None else None
        for pkt in _demux_landed(cont, stream, tick, tb,
                                  [fb_tick] if fb_tick is not None else []):
            if pkt.pts is None:
                continue
            if _cancelled(cancel_key, cancel_gen):
                raise _DecodeCancelled(path)
            if end_tick is not None and pkt.pts >= end_tick:
                break
            try:
                for fr in stream.decode(pkt):
                    ts = (fr.pts or 0) * float(fr.time_base or tb)
                    us = round(ts * 1e6)
                    if keep_from_us is not None and us < keep_from_us:
                        continue
                    if end_us is not None and us >= end_us:
                        continue
                    out.append(us)
            except av.InvalidDataError:
                continue
        # Дренаж задержанных B-кадров своего диапазона (у последнего —
        # всего хвоста файла).
        try:
            for fr in stream.decode(None):
                ts = (fr.pts or 0) * float(fr.time_base or tb)
                us = round(ts * 1e6)
                if keep_from_us is not None and us < keep_from_us:
                    continue
                if end_us is not None and us >= end_us:
                    continue
                out.append(us)
        except av.FFmpegError:
            pass
    finally:
        cont.close()
    return out


def _is_mono(part) -> bool:
    """Выход декодера строго растёт (иначе метки недостоверны)."""
    return all(b > a for a, b in zip(part, part[1:]))


def _scan_visible(path: str, tb: float, kf_us, n_seg: int, progress=None,
                  *, background: bool = False):
    """Фаза 2: видимые PTS N сегментами (по группам ключевых кадров).

    Возвращает (список PTS, mono_ok): mono_ok=False — выход декодера
    немонотонен (значения меток недостоверны, напр. AVI+B-кадры без PTS:
    порядок выдачи при этом истинный). Слияние — sort+dedupe (дубли
    перекрытий побитово равны).

    ``progress`` (опц.) — callable(доля 0..1) по готовым сегментам.
    Порядок кадров сохраняется (части раскладываются по индексам запусков).

    ``background`` — сборка идёт фоном (задача ещё не открыта): новые
    сегменты уступают чужому живому спросу. Сборка по требованию (первый
    кадр открытой задачи) не уступает никому: иначе чужое воспроизведение
    навсегда останавливает первый кадр этой задачи.
    """
    n_seg = max(1, min(int(n_seg), len(kf_us) or 1))
    if n_seg <= 1:
        out = _decode_range(path, float(tb), None, None)
        if progress is not None:
            progress(1.0)
        return out, _is_mono(out)
    # Делим ключевые кадры на непрерывные группы (остаток — первым).
    # Каждый запуск seek'ится на ОДИН ключевой раньше своей границы
    # и хранит оттуда же: leading B-кадры open-GOP (presentation раньше
    # своего I, в потоке — позже) иначе не декодируются ни в одном
    # сегменте (сосед уже оборвал demux на пакете этого I). Перекрытие
    # даёт дубли whole-GOP — их снимает sort+dedupe при слиянии (pts
    # дублей побитово равны: та же картинка). Посадка каждого seek'а
    # по-прежнему проверяется (_demux_landed с fallback ещё раньше).
    per, rem = divmod(len(kf_us), n_seg)
    launches = []
    lo = 0
    for k in range(n_seg):
        hi = lo + per + (1 if k < rem else 0)
        seek = kf_us[lo - 1] if lo > 0 else None
        end = kf_us[hi] if hi < len(kf_us) else None
        fb = kf_us[lo - 2] if lo > 1 else None
        # keep = seek: храним с точки посадки (включая leading B-кадры
        # open-GOP и их референсы); дубли перекрытия снимает слияние.
        launches.append((seek, end, fb))
        lo = hi
    f_tb = float(tb)
    parts: list = [None] * len(launches)
    with ThreadPoolExecutor(max_workers=n_seg) as ex:
        # Запуск сегментов — через гейт живого спроса: пока кто-то смотрит
        # или ждёт кадры, новые сегменты не стартуем (CPU — воспроизведению).
        # In-flight сегменты доделываются (не убиваем): порядок частей
        # сохраняется раскладкой по индексам запусков.
        queue = list(enumerate(launches))
        futs = {}
        done = 0
        while queue or futs:
            while (queue and len(futs) < n_seg
                   and not _index_should_pause(path, background)):
                k, (sk, e, fb) = queue.pop(0)
                futs[ex.submit(_decode_range, path, f_tb, sk, e, sk, fb)] = k
            if not futs:
                # Запускать не даём (горячий спрос), ждать нечего — пауза.
                time.sleep(0.5)
                continue
            finished, _ = wait(futs, return_when=FIRST_COMPLETED)
            for fut in finished:
                k = futs.pop(fut)
                parts[k] = fut.result()
                done += 1
                if progress is not None:
                    progress(done / len(launches))
    out = []
    for part in parts:
        out.extend(part)
    # Перекрытие соседей даёт дубли (целая GOP передекодирована дважды):
    # pts дублей побитово равны — та же картинка. Стыки при перекрытии
    # немонотонны (хвост соседа левее своей головы), поэтому sort.
    # На здоровых файлах перекрытие пусто по смыслу: дубли — только
    # точные, итог равен однопроходному (тест single==parallel держит).
    # Монотонность — ПО ЧАСТЯМ (стыки немонотонны штатно): инверсия
    # внутри части означает недостоверные метки.
    mono_ok = all(_is_mono(part) for part in parts if part)
    out.sort()
    dedup = []
    for u in out:
        if not dedup or u != dedup[-1]:
            dedup.append(u)
    return dedup, mono_ok


def _build_index(path: str, background: bool = False) -> _Index:
    """Собрать индекс, переиспользуя in-memory кэш по (path, size, mtime_ns)."""
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    except OSError:
        return _Index(path, background=background)

    with _INDEX_CACHE_LOCK:
        idx = _INDEX_CACHE.get(key)
        if idx is not None:
            _INDEX_CACHE.move_to_end(key)
            return idx

    idx = _Index(path, background=background)
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE[key] = idx
        _INDEX_CACHE.move_to_end(key)
        while len(_INDEX_CACHE) > _INDEX_CACHE_MAX:
            _INDEX_CACHE.popitem(last=False)
    return idx


class _Index:
    """Индекс кадров: видимые (декодируемые) PTS и границы GOP.

    Три разные величины:

    * ``packet_total`` — число демукс-пакетов (по заголовку/пакетами);
    * ``total`` — число реально декодируемых кадров (таймлайн, адресация);
    * ``skipped`` — пакеты без картинки (битые access unit).

    ``visible_pts`` хранит PTS каждого видимого кадра в display-порядке
    (целые микросекунды) — именно по нему строится ``idx -> PTS`` и границы
    GOP. Битый пакет не даёт кадра, но и не сдвигает индексы остальных:
    соседние кадры сохраняют свои номера.

    Шкалы: внутри индекса всё в СЫРЫХ единицах контейнера (как отдаёт
    PyAV); наружу через get_visible_pts — нормализованные к нулю
    (минус start_offset_us), как их видят ffmpeg и OpenCV. Движок
    (seek'и, bisect) трогает только сырые значения.
    """

    def __init__(self, path: str, background: bool = False) -> None:
        try:
            st = os.stat(path)
            size, mtime_ns = st.st_size, st.st_mtime_ns
        except OSError:
            size = mtime_ns = None

        cached = _cache_load(path, size, mtime_ns)
        pts_unreliable = None  # задаёт свежая ветка; кэш — ниже.
        if cached is not None:
            (packet_total, visible, kf_us, tb_s, fps, width, height,
             start_offset_us, cached_unreliable) = cached
            if tb_s is None:
                # Старый формат кэша (без параметров): доберём лёгким
                # открытием потока, без декода.
                self.tb, self.fps, self.width, self.height = \
                    _stream_params(path)
            else:
                self.tb = Fraction(tb_s)
                self.fps = fps or 0.0
                self.width = width or 0
                self.height = height or 0
        else:
            # Фаза 1 — быстрый demux-скан (пакеты + ключевые кадры).
            key = os.path.abspath(path)
            try:
                (tb, fps, width, height, packet_total, kf_us,
                 start_offset_us) = _scan_packets(
                     path,
                     lambda f: _report_index_progress(key, 0.15 * f))
                self.tb = tb
                self.width = width
                self.height = height
                self.fps = fps
                # Фаза 2 — параллельный декод по сегментам ключевых кадров.
                n_seg = min(INDEX_WORKERS, len(kf_us)) if kf_us else 1
                scanned, mono_ok = _scan_visible(
                    path, float(tb), kf_us, n_seg,
                    lambda f: _report_index_progress(key, 0.15 + 0.85 * f),
                    background=background)
                visible = array.array("q", scanned)
                # Недостоверные метки: пакетов с PTS нет вообще либо выход
                # декодера немонотонен (гадание по DTS). Порядок выдачи при
                # этом истинен — сортировка противопоказана, отбор — по n.
                pts_unreliable = bool(
                    (packet_total == 0 and len(visible) > 0)
                    or not mono_ok)
                _cache_save(path, size, mtime_ns, packet_total, visible, kf_us,
                            tb, fps, width, height, start_offset_us,
                            pts_unreliable)
            finally:
                # Сборка кончилась (успех/ошибка): прогресс больше не нужен.
                _clear_index_progress(key)

        self.packet_total = packet_total
        self.start_offset_us = int(start_offset_us or 0)
        if pts_unreliable is None:
            # Ветка кэша: флаг из записи (v3 — всегда есть); поле
            # отсутствует только в чужой записи — тогда по пакетному
            # признаку класса «вообще без PTS».
            pts_unreliable = (
                cached_unreliable if cached_unreliable is not None
                else (self.packet_total == 0 and len(visible) > 0))
        self.pts_unreliable = bool(pts_unreliable)
        if self.pts_unreliable:
            ordered = array.array("q", visible)
        else:
            # Канонический порядок: сортировка по PTS. Для упорядоченных
            # файлов — тождественное преобразование (sha совладает).
            ordered = array.array("q", sorted(visible))
        if not self.fps and len(ordered) > 1:
            # Поток без заявленной частоты (напр. Theora avg_rate 0/0):
            # средняя по таймлайну — честная оценка для display.
            span_s = (max(ordered) - min(ordered)) / 1e6
            if span_s > 0:
                self.fps = (len(ordered) - 1) / span_s
        self.visible_pts = ordered
        self.total = len(visible)
        self.skipped = max(0, self.packet_total - self.total)
        self.bounds: List[int] = _make_bounds(self.visible_pts, kf_us)

    def gop_of(self, frame: int) -> Optional[int]:
        """Номер GOP, содержащего кадр, или None (до первого ключевого)."""
        if not 0 <= frame < self.total:
            return None
        g = bisect.bisect_right(self.bounds, frame) - 1
        return g if 0 <= g < len(self.bounds) - 1 else None


class _GopTask:
    """Текущий декод одной GOP: кадры появляются по мере декодирования.

    Формат хранения — JPEG (под quality/scale запроса): компактно, в кэш
    вмещаются даже огромные GOP (crowd 250 кадров ≈ 1.5 ГБ BGR, но ~40 МБ
    JPEG), поэтому перемотка назад не передикодирует. Кодирование выполняет
    поток декода (по параметрам первого обращения к группе).
    """

    def __init__(self, quality: int, scale: float) -> None:
        self.frames: Dict[int, bytes] = {}
        self._events: Dict[int, threading.Event] = {}
        self._lock = threading.Lock()
        self.error: Optional[BaseException] = None
        self.done = False
        self.abandoned = False  # декод брошен: спрос умер, кэшируем частичное
        self.waiters = 0  # заблокированных ждунов (защита живого спроса)
        self.reserved = 0  # байты, зарезервированные в _ByteBudget под этот кэш
        self.quality = quality
        self.scale = scale
        self.speculative = False  # префетч: может быть сброшен прыжком
        self.gen = 0  # поколение позиции, при котором задача создана
        self.holds_demand_slot = False  # держит слот demand-семафора провайдера
        self.fanout_pending: Optional[tuple] = None  # (g,q,s,dir): веер
        # после посадки demand-задачи (не сразу при создании — иначе веер
        # конкурирует с собственным декодом за CPU)
        self.born = time.monotonic()  # для диагностики churn'а задач
        self.puts = 0  # кадров положено (диагностика)

    def put(self, frame: int, bgr: "numpy.ndarray") -> None:
        jpeg = _Provider._encode(bgr, self.quality, self.scale)
        if jpeg is None:
            return
        with self._lock:
            self.frames[frame] = jpeg
            self.puts += 1
            ev = self._events.pop(frame, None)
        if ev is not None:
            ev.set()

    def mark_done(self) -> None:
        with self._lock:
            self.done = True

    def fail(self, exc: BaseException) -> None:
        with self._lock:
            self.error = exc
            self.done = True

    def wait(self, frame: int) -> Optional[bytes]:
        """Ждать JPEG-кадр (или завершение декода без него)."""
        with self._lock:
            self.waiters += 1
        try:
            while True:
                with self._lock:
                    j = self.frames.get(frame)
                    err = self.error
                    done = self.done
                if j is not None:
                    return j
                if err is not None or done:
                    return None
                self._event_for(frame).wait(0.15)
        finally:
            with self._lock:
                self.waiters -= 1

    def orphaned(self) -> bool:
        """Задачу никто не ждёт (кандидат на аборт при мёртвом спросе)."""
        with self._lock:
            return self.waiters == 0

    def _event_for(self, frame: int) -> threading.Event:
        with self._lock:
            ev = self._events.get(frame)
            if ev is None:
                ev = threading.Event()
                self._events[frame] = ev
            return ev


class _Provider:
    """Провайдер одного видеофайла: индекс + кэш GOP (JPEG) + префетч.

    Группы кэшируются как **готовые JPEG** под ключом (GOP, quality, scale):
    декодируем BGR один раз, а кадры храним сжатыми. Это позволяет вмещать
    огромные группы (crowd 250 кадров ≈ 1.5 ГБ BGR, но ~40 МБ JPEG) и делает
    обратную перемотку дешёвой — без повторного декода. Смена ползунков
    (quality/scale) создаёт отдельный кэш, но пока настройки фиксированы,
    перемотка в обе стороны идёт из памяти.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._index: Optional[_Index] = None
        # Снятая при создании идентичность файла: _same_file() сверяет,
        # не подменили ли файл вручную (тогда объект сиротеем в _get_provider).
        self._surveyed = _survey_file(path)
        self._ilock = threading.Lock()
        self._cache: "OrderedDict[tuple, Dict[int, bytes]]" = OrderedDict()
        self._gop_sizes: Dict[tuple, int] = {}  # фактические байты GOP в кэше
        self._tasks: Dict[tuple, _GopTask] = {}
        self._scheduled: set[tuple] = set()
        # Детектор шага для направленного префетча: воспроизведение идёт
        # строго ±1 (см. nextPlayPosition во фронте), прыжки — большие
        # дельты. Два подряд шага одного знака = подтверждённый обход.
        self._last_idx: Optional[int] = None
        self._last_step: int = 0
        self._walk_dir: int = 0  # последнее подтверждённое направление
        self._gen = 0  # поколение позиции: каждый разрыв обхода (прыжок,
        # смена знака) инвалидирует queued-спекуляцию прошлого места
        self._last_demand = 0.0  # monotonic-время последнего get_frame
        # Сборки по требованию, ждущие _build_lock: пока такая есть, путь
        # горячий и фоновая сборка того же файла не паркуется (иначе она
        # держит лок и ждёт чужой спрос — взаимная блокировка).
        self._fg_waiters = 0
        self._demand_sem = threading.BoundedSemaphore(DEMAND_PER_PROVIDER)
        # Отдельный лок сборки индекса: сама сборка (минуты на гигабайтах)
        # идёт ВНЕ _ilock, иначе весь провайдер (кэш-хиты, финализация
        # задач, debug-снапшот) встаёт заодно со сборкой.
        self._build_lock = threading.Lock()

    @staticmethod
    def _key(g: int, quality: int, scale: float) -> tuple:
        """Ключ кэша GOP: номер группы + параметры просмотра (масштаб округлён)."""
        return (g, int(quality), round(float(scale), 2))

    def _same_file(self) -> bool:
        """Файл на диске — тот же, что при создании провайдера.

        Нет файла (удаление/копирование в процессе) — считаем тем же:
        удаление обслуживает контур cancel_path/close_source, а флоппинг
        на недописанном файле лишь плодил бы провайдеров.
        """
        current = _survey_file(self.path)
        return current is None or current == self._surveyed

    @staticmethod
    def _gop_bytes(idx, g: int) -> int:
        n = min(idx.bounds[g + 1], idx.total) - idx.bounds[g]
        return n * idx.width * idx.height * 3

    # --- индекс ---
    def _ensure_index(self, background: bool = False) -> _Index:
        with self._ilock:
            if self._index is not None:
                return self._index
        # Строим вне _ilock (один строитель на провайдер): минуты сборки
        # не держат ни кэш-хиты, ни финализацию, ни debug-снапшот.
        # Сборка по требованию отмечает путь горячим на всё время ожидания
        # лока: фоновая сборка того же файла не имеет права парковаться под
        # чужим спросом, иначе валидация/экспорт ждут её вечно.
        if not background:
            with self._ilock:
                self._fg_waiters += 1
        try:
            with self._build_lock:
                with self._ilock:
                    if self._index is not None:
                        return self._index
                idx = _build_index(self.path, background=background)
                with self._ilock:
                    if self._index is None:
                        self._index = idx
                    return self._index
        finally:
            if not background:
                with self._ilock:
                    self._fg_waiters -= 1

    # --- кэш ---
    def _cache_hit(self, key: tuple, index: int) -> Optional[bytes]:
        with self._ilock:
            d = self._cache.get(key)
            if d is None:
                return None
            j = d.get(index)
        # Recency — в глобальном LRU (листовой лок, после _ilock).
        if j is not None:
            _touch(self.path, key)
        return j

    def _cache_put(self, key: tuple, frames: Dict[int, bytes],
                   reserved: int) -> None:
        # Слияние, а не замена: брошенная mid-decode задача кладёт частичное
        # покрытие, следующая demand-докачка — остаток. Без merge каждый
        # медленный GOP (декод дольше IDLE-окна) начинался бы с нуля при
        # каждом кадре: прогресс не монотонный — вечный фриз. С merge
        # покрытие только растёт, повторный декод — только недостающего.
        with self._ilock:
            d = self._cache.get(key)
            if d is None:
                d = {}
                self._cache[key] = d
                self._gop_sizes[key] = 0
            added = 0
            for idx, blob in frames.items():
                if idx not in d:
                    d[idx] = blob
                    added += len(blob)
            self._gop_sizes[key] += added
        _BUDGET.land_in_cache(reserved, added)
        _touch(self.path, key)
        _evict_global()

    # --- декод GOP ---
    @staticmethod
    def _encode(bgr, quality: int, scale: float) -> Optional[bytes]:
        """JPEG из готового BGR-массива под запрошенные quality/scale."""
        if scale < (1.0 - 1e-6):
            h, w = bgr.shape[:2]
            nh, nw = max(1, round(h * scale)), max(1, round(w * scale))
            if (nh, nw) != (h, w):
                bgr = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        return buf.tobytes() if ok else None

    def _decode_gop(self, g: int, task: _GopTask) -> None:
        try:
            idx = self._ensure_index()
            start = idx.bounds[g]
            end = min(idx.bounds[g + 1], idx.total)
            tb = float(idx.tb)
            vpts = idx.visible_pts
            seek_tick = int((vpts[start] / 1e6) / tb + 0.5)
            # Fallback — старт предыдущей GOP: посадка проверяется,
            # при промахе откатываемся и додекодируем (раннее отсекается
            # ниже по vi < start).
            fb_tick = None
            if g > 0:
                fb_tick = int((vpts[idx.bounds[g - 1]] / 1e6) / tb + 0.5)
            cancel_key = os.path.abspath(self.path)
            cancel_gen = _cancel_gen(self.path)
            # Резервируем место под BGR-массивы на время декода; при попадании
            # в кэш JPEG-байты занимают меньше, разница освобождается.
            task.reserved = self._gop_bytes(idx, g)
            _BUDGET.reserve(task.reserved)
            with _HEAVY:
                cont = av.open(self.path)
                try:
                    stream = cont.streams.video[0]
                    demux = _demux_landed(
                        cont, stream,
                        None if idx.pts_unreliable else seek_tick, tb,
                        [] if idx.pts_unreliable else
                        ([fb_tick] if fb_tick is not None else []))
                    # Маппинг выхода в индексы: обычно — bisect сырого PTS
                    # по таймлайну; файлам без PTS у пакетов значения
                    # недостоверны (порядок выдачи — истина) — кладём по
                    # счётчику выхода с начала (seek'а нет, demux с нуля).
                    seq = 0

                    def _map(fr):
                        nonlocal seq
                        if idx.pts_unreliable:
                            vi = start + seq
                            seq += 1
                            return vi
                        fs = (fr.pts or 0) * float(fr.time_base or tb)
                        return bisect.bisect_left(vpts, round(fs * 1e6))

                    done = False
                    # Per-packet декод: битый access unit группы лишь
                    # пропускается, остальные кадры группы не теряются.
                    # Аборт: спрос умер (пауза) И задачу никто не ждёт —
                    # бросаем декод, кэшируем частичное; ждуны недодекодированных
                    # кадров получат None. Живой спрос (waiters > 0) не трогаем:
                    # окну attach'а всегда хватает свежего demand-метки входа.
                    for pkt in demux:
                        if _cancelled(cancel_key, cancel_gen):
                            raise _DecodeCancelled(self.path)
                        if task.orphaned() and self._provider_idle():
                            task.abandoned = True
                            done = True
                            break
                        # Протухшая спекуляция (прыжок случился прямо во время
                        # декода): бросаем, CPU — новому месту. Усыновлённые
                        # спросом задачи (speculative=False) не трогаем.
                        # Чтение _gen без лока — benign race: опоздание аборта
                        # на доли пакета, корректность не задета.
                        if task.speculative and task.gen != self._gen:
                            task.abandoned = True
                            done = True
                            break
                        if done:
                            break
                        try:
                            for fr in stream.decode(pkt):
                                vi = _map(fr)
                                if vi < start:
                                    continue  # B-кадры предыдущей GOP (display)
                                if vi >= end:
                                    done = True
                                    break
                                task.put(vi, fr.to_ndarray(format="bgr24"))
                        except av.InvalidDataError:
                            continue
                    # Хвост декодера: последние B-кадры группы.
                    if not done and self._demand_alive():
                        try:
                            for fr in stream.decode(None):
                                vi = _map(fr)
                                if vi < start:
                                    continue
                                if vi >= end:
                                    break
                                task.put(vi, fr.to_ndarray(format="bgr24"))
                        except av.FFmpegError:
                            pass
                finally:
                    cont.close()
            task.mark_done()
        except BaseException as e:  # noqa: BLE001 — завершение задачи для ждунов
            task.fail(e)

    def _run_pooled(self, key: tuple, task: _GopTask) -> None:
        g, _, _ = key
        # Устаревшая спекуляция (прыжок случился, пока задача стояла
        # в очереди пула): декод не стартуем, сразу завершаем. Demand-задачи
        # (speculative=False) и спекуляция текущего поколения идут как обычно.
        # Сброс — только без ждунов и под локом задачи: усыновление спросом
        # (_task_for) идёт под тем же локом, гонка «сброс vs attach» закрыта
        # в обе стороны (проигравший усыновлению видит done и создаёт свежую).
        with self._ilock:
            gen = self._gen
        with task._lock:
            drop = task.speculative and task.gen != gen and task.waiters == 0
        if drop:
            with task._lock:
                task.abandoned = True
            task.mark_done()
            _stat_inc("dropped_stale")
            self._finish_task(key, task)
            return
        try:
            self._decode_gop(g, task)
        finally:
            # Финализация обязательна: иначе слот demand-семафора течёт,
            # а ждун висит вечно (падение _ensure_index до внутреннего
            # try _decode_gop — напр. отмена при удалении).
            self._finish_task(key, task)

    def _walk_direction(self, index: int) -> int:
        """Направление подтверждённого обхода: +1 / -1 / 0 (неизвестно).

        Подтверждение — два подряд ненулевых шага одного знака (такие даёт
        воспроизведение: кадры запрашиваются строго по порядку). Первый
        запрос и повтор кадра дают 0. Смена знака мелким шагом (разворот,
        рассинхрон пайплайна) — тоже 0, но БЕЗ сброса направления
        (гистерезис) и без движения поколения: путаница рассосётся за пару
        шагов, веер в обе стороны покрывает. Только шаг > _WALK_JUMP_STEP —
        настоящий прыжок: сброс направления + новое поколение (queued-
        спекуляция прошлого места сбрасывается). Только производительность,
        на корректность отдачи не влияет.
        """
        with self._ilock:
            step = 0 if self._last_idx is None else index - self._last_idx
            if step != 0 and self._last_step != 0 \
                    and (step > 0) == (self._last_step > 0):
                direction = 1 if step > 0 else -1
                self._walk_dir = direction
                if abs(step) > _WALK_JUMP_STEP:
                    # Дальний прыжок по ходу движения: направление верное,
                    # но позиция разорвана — поколение двигается, queued-
                    # спекуляция прошлого места сбрасывается.
                    self._gen += 1
            else:
                direction = 0
                if step != 0 and self._last_idx is not None \
                        and abs(step) > _WALK_JUMP_STEP:
                    # Настоящий прыжок — подтверждённого направления больше
                    # нет, поколение двигается.
                    self._walk_dir = 0
                    self._gen += 1
            if step != 0:
                self._last_step = step
            self._last_idx = index
            return direction

    def _walk_direction_peek(self) -> int:
        """Последнее подтверждённое направление без обновления состояния
        (для цепочного префетча из пула)."""
        with self._ilock:
            return self._walk_dir

    @staticmethod
    def _fanout_depth(direction: int) -> int:
        """Глубина веера непосредственных соседей по направлению обхода.

        Грев строго в направлении движения. Подтверждённый ход ВПЕРЁД
        (direction > 0) не греем вовсе: вход в следующий GOP всегда с его
        начала (head≈0), demand-путь отдаёт первый кадр за ~десятки мс —
        а каждый спекулятивный декод отбирает CPU у demand-стрима (замер:
        13–17 к/с вместо ~95). Ход НАЗАД (< 0, вход с конца GOP = полный
        форвард-декод) греет глубоко: 2×PREFETCH_AHEAD, чтобы очередь не
        осушалась за время хвостового затора. Посадка (0, направления нет):
        назад — глубоко, вперёд — только ближний сосед (реализует
        вызывающий веер): не та сторона дёшево инвалидируется gen-guard'ом
        при следующем прыжке, а лишний форвард-декод душит demand-стрим.
        """
        if direction > 0:
            return 0
        if direction < 0:
            return 2 * PREFETCH_AHEAD
        return PREFETCH_AHEAD

    def _fanout_depth_live(self, direction: int) -> int:
        """Веер с учётом живых ждунов: пока кадры реально ждут, спекуляция
        ужата до ближнего соседа — demand-декод получает почти весь CPU.

        Замер: деливший CPU веер растягивал хвостовой затор ~10с (q95,
        GOP-259) вместо ~4-5с на полном CPU. После затора (ждунов нет)
        веер снова полный — догоняющий прогрев свободными ядрами.
        """
        depth = self._fanout_depth(direction)
        if depth > 1 and _any_waiters():
            return 1
        return depth

    def _finish_task(self, key: tuple, task: _GopTask) -> None:
        # Слот demand-семафора — первым (без локов): декод завершён,
        # соседи по провайдеру могут стартовать немедленно.
        if task.holds_demand_slot:
            task.holds_demand_slot = False
            self._demand_sem.release()
        with self._ilock:
            self._tasks.pop(key, None)
            self._scheduled.discard(key)
        if isinstance(task.error, _DecodeCancelled):
            # Путь удалён: тихо освобождаем резерв, без кэша, варнингов
            # и цепочного префетча. Ждуны уже получили None через wait().
            if task.reserved:
                _BUDGET.release(task.reserved)
            return
        if task.error is not None:
            logger.warning("gop task failed %s: %r", key, task.error)
            _stat_inc("error")
        if not task.error and task.frames:
            self._cache_put(key, task.frames, task.reserved)
            _stat_inc("landed")
        elif task.reserved:
            # Освобождаем и неизрасходованную часть резерва (JPEG < BGR).
            _BUDGET.release(task.reserved)
            _stat_inc("empty")
        g, q, s = key
        # Отложенный веер demand-задачи: соседи стартуют ПОСЛЕ посадки,
        # когда CPU уже свободен (глубина — свежая, по текущему спросу).
        # Ошибочным задачам веер не положен.
        pending, task.fanout_pending = task.fanout_pending, None
        if pending is not None and task.error is None:
            g2, q2, s2, d2 = pending
            # Только что отданный спрос — зритель ЗДЕСЬ: освежаем метку,
            # иначе на медленной машине сам demand-декод переживает
            # PREFETCH_IDLE_S и веерные дети рождаются сиротами в
            # «простаивающем» провайдере — idle-abandon бросает их на
            # первом же пакете с нулём кадров (прогрева соседей нет).
            self._note_demand()
            self._prefetch(g2, q2, s2, d2,
                           depth=self._fanout_depth_live(d2))
        # Цепочный префетч — только в простое без ждунов (решение внутри
        # _prefetch): паузный глубокий прогрев. При живом спросе цепочки —
        # это стампид, CPU-starвящий demand-GOP.
        # Финализация не должна ронять пул (напр. битый индекс внутри
        # _ensure_index префетча): задача уже завершена, глотаем с дебагом.
        try:
            self._prefetch(g, q, s, self._walk_direction_peek(), chained=True)
        except Exception:  # noqa: BLE001 — см. выше
            logger.debug("prefetch after finish failed for %s", key)

    def _prefetch(self, g: int, quality: int, scale: float,
                   direction: int = 1, chained: bool = False,
                   depth: Optional[int] = None) -> None:
        """Прогреть соседние GOP в фоне: вперёд (direction >= 0, по
        умолчанию — как раньше) или назад (direction < 0).

        Admission-контроль: давление памяти останавливает только ЦЕПОЧНЫЙ
        префетч (chained=True, рекурсивное забегание далеко вперёд —
        иначе вытесняет demand-GOP и каждый кадр декодируется заново,
        коллапс вместо ускорения). Плюс общий гейт выше: пока жив
        незавершённый demand-декод, не греем вообще ничего (даже соседей).
        Цепочки дополнительно требуют полного простоя (ни одного ждуна
        ни на одной задаче): при живом спросе дальняя спекуляция лишь
        отбирает CPU у demand-декода.
        """
        if self._awaited_demand():
            # Незавершённый demand-декод (чей-то ждун или свежий прыжок
            # до attach'а): весь CPU — ему. Соседи подождут; иначе холодная
            # граница делится CPU и каждый кадр стоит секунды (фриз).
            return
        if chained:
            if _BUDGET.pressured():
                return
            if _any_waiters():
                return
            if not _demand_fresh():
                # Спрос умер (редактор закрыт / пауза дольше IDLE):
                # цепочки стоят, иначе каскад до конца файла без зрителя.
                return
        idx = self._ensure_index()
        # Посадка (direction == 0, направления нет) греет обе стороны, но
        # вперёд — только ближнего соседа: вход в следующий GOP всегда
        # с его начала, demand-путь отдаёт первый кадр за десятки мс,
        # а каждый лишний спекулятивный декод отбирает CPU у demand-стрима
        # (фризы после прыжков/переоткрытий). Назад — глубоко: вход
        # с конца GOP стоит полного форвард-декода. Ход — только свою.
        steps = (1, -1) if direction == 0 else ((-1 if direction < 0 else 1),)
        dmax = PREFETCH_AHEAD if depth is None else max(0, depth)
        for step in steps:
            side_max = 1 if (direction == 0 and step > 0) else dmax
            for d in range(1, side_max + 1):
                ng = g + step * d
                if ng < 0 or ng >= len(idx.bounds) - 1:
                    break
                nkey = self._key(ng, quality, scale)
                with self._ilock:
                    if nkey in self._cache or nkey in self._tasks or nkey in self._scheduled:
                        continue
                    self._scheduled.add(nkey)
                    task = _GopTask(quality, scale)
                    task.speculative = True
                    task.gen = self._gen
                    self._tasks[nkey] = task
                try:
                    # Спекуляция — в свой пул (не подпирает demand в FIFO).
                    _PREFETCH_POOL.submit(self._run_pooled, nkey, task)
                except Exception:
                    # Пул остановлен (завершение приложения) — убираем как несостоявшийся.
                    with self._ilock:
                        self._tasks.pop(nkey, None)
                        self._scheduled.discard(nkey)

    # --- чтение кадра ---
    def _note_demand(self) -> None:
        self._last_demand = time.monotonic()

    def _demand_alive(self) -> bool:
        return (time.monotonic() - self._last_demand) <= PREFETCH_IDLE_S

    def _provider_idle(self) -> bool:
        """Никто ничего не ждёт (ни на одной задаче) и свежих обращений нет.

        Именно это — сигнал «можно бросать/не продолжать»: счётчик времени
        входов сам по себе врёт при секвенциальном клиенте (следующий вход
        только после ответа, а ответ медленный без префетча — deadlock
        голодания). Ждуны — честный признак живого спроса.
        """
        with self._ilock:
            if any(t.waiters > 0 for t in self._tasks.values()):
                return False
        return not self._demand_alive()

    def _index_if_ready(self) -> Optional[_Index]:
        """Индекс, если уже собран (без блокировки на сборке)."""
        with self._ilock:
            return self._index

    def _awaited_demand(self) -> bool:
        """Есть ли незавершённый demand-декод (спекуляция не в счёт).

        Проверяется и до attach'а ждуна: свежий прыжок уже создал задачу,
        а ждун подцепится миллисекундами позже — соседи всё равно ждут.
        Трупы невозможны: задачи всегда финишируют (try/finally в пуле),
        done не считаются."""
        with self._ilock:
            return any(not t.speculative and not t.done
                       for t in self._tasks.values())

    def get_frame(self, index: int, quality: int = JPEG_QUALITY,
                  scale: float = FRAME_SCALE) -> tuple:
        """Возвращает (jpeg|None, info): info = {source, abandoned}.

        ``source``: cache | task | single | range | abandoned.
        """
        self._note_demand()
        idx = self._ensure_index()
        if not 0 <= index < idx.total:
            return None, {"source": "range", "abandoned": False}

        g = idx.gop_of(index)
        direction = self._walk_direction(index)
        if g is not None:
            key = self._key(g, quality, scale)
            j = self._cache_hit(key, index)
            if j is not None:
                # Группа в кэше — соседей греем только на прыжке/ходе назад
                # (depth по _fanout_depth_live): при ходе вперёд вход в следующий
                # GOP с его начала отдаётся demand-путём без stall'а, а веер
                # лишь отбирал бы CPU у стрима. При живых ждунах веер ужáт
                # до ближнего соседа — demand забирает почти весь CPU.
                self._prefetch(g, quality, scale, direction,
                               depth=self._fanout_depth_live(direction))
                return j, {"source": "cache", "abandoned": False}
            task = self._task_for(g, quality, scale, direction)
            if task is not None:
                j = task.wait(index)
                if j is not None:
                    return j, {"source": "task", "abandoned": False}
                if task.abandoned:
                    # Брошенная задача: не 404 сразу, а одиночный декод
                    # ниже — медленный кадр лучше дырки в воспроизведении.
                    # 404 — только если кадр реально недекодируем.
                    logger.debug("gop task abandoned for frame %s, "
                                 "single fallback", index)
                    single = self._read_one(index, quality, scale)
                    return single, {"source": "single", "abandoned": True}
        single = self._read_one(index, quality, scale)
        return single, {"source": "single", "abandoned": False}

    def _task_for(self, g: int, quality: int, scale: float,
                   direction: int = 1) -> Optional[_GopTask]:
        """Создать (и запустить в пуле) задачу GOP, если её ещё нет."""
        key = self._key(g, quality, scale)
        with self._ilock:
            task = self._tasks.get(key)
            if task is None:
                task = _GopTask(quality, scale)
                self._tasks[key] = task
                created = True
            else:
                # Спрос усыновляет спекулятивную задачу: раз кадр реально
                # ждут, tasks-gen её больше не сбросит (иначе ждун получил
                # бы None вместо кадра после прыжка назад). Под локом задачи
                # (порядок _ilock -> task._lock везде): done-задачу не
                # усыновляем, а создаём свежую demand-задачу.
                with task._lock:
                    if task.done:
                        task = _GopTask(quality, scale)
                        self._tasks[key] = task
                        created = True
                    else:
                        task.speculative = False
                        created = False
        if created:
            # Слот demand-семафора — ВНЕ _ilock (иначе дедлок: _finish_task
            # берёт _ilock чтобы слот освободить). Блокирует HTTP-поток,
            # не пул: чужие провайдеры декодируют своим чередом.
            # Ждём ограниченно: при утечке/пробке слотов кадр придёт
            # медленно через _read_one, а не зависнет навсегда.
            if not self._demand_sem.acquire(timeout=DEMAND_SLOT_TIMEOUT):
                logger.warning("demand slots exhausted for %s, single fallback",
                               self.path)
                with self._ilock:
                    self._tasks.pop(key, None)
                    self._scheduled.discard(key)
                return None
            task.holds_demand_slot = True
            try:
                _DECODE_POOL.submit(self._run_pooled, key, task)
            except Exception:
                # Пул остановлен (завершение приложения) — как несостоявшийся.
                with self._ilock:
                    self._tasks.pop(key, None)
                    self._scheduled.discard(key)
                task.holds_demand_slot = False
                self._demand_sem.release()
                return None
            # Веер соседей — НЕ сразу: сначала demand декодирует в одиночку
            # (весь CPU — ждущему кадру), соседи стартуют из _finish_task
            # по факту посадки. Иначе прыжок топил бы собственный декод
            # в конкуренции (фризы после прыжков/переоткрытий).
            # При подтверждённом ходе вперёд веера всё равно нет (depth=0).
            # Глубину считаем в момент посадки (свежую), не сейчас.
            task.fanout_pending = (g, quality, scale, direction)
        return task

    # --- одиночный seek (до первого ключевого кадра и прочие огрехи) ---
    def _read_one(self, index: int, quality: int, scale: float) -> Optional[bytes]:
        idx = self._ensure_index()
        if not 0 <= index < idx.total:
            return None
        tb = float(idx.tb)
        vpts = idx.visible_pts
        target_us = vpts[index]
        g = idx.gop_of(index)
        seek_us = vpts[idx.bounds[g]] if g is not None else vpts[0]
        seek_tick = int((seek_us / 1e6) / tb + 0.5)
        fb_tick = None
        if g is not None and g > 0:
            fb_tick = int((vpts[idx.bounds[g - 1]] / 1e6) / tb + 0.5)
        cancel_key = os.path.abspath(self.path)
        cancel_gen = _cancel_gen(self.path)
        try:
            cont = av.open(self.path)
            try:
                stream = cont.streams.video[0]
                demux = _demux_landed(
                    cont, stream,
                    None if idx.pts_unreliable else seek_tick, tb,
                    [] if idx.pts_unreliable else
                    ([fb_tick] if fb_tick is not None else []))
                seq = 0
                for pkt in demux:
                    if _cancelled(cancel_key, cancel_gen):
                        raise _DecodeCancelled(self.path)
                    try:
                        for fr in stream.decode(pkt):
                            if idx.pts_unreliable:
                                # Порядок выдачи — истина: n-й выход
                                # с начала файла — кадр n.
                                if seq == index:
                                    return self._encode(
                                        fr.to_ndarray(format="bgr24"),
                                        quality, scale)
                                seq += 1
                                continue
                            fs = (fr.pts or 0) * float(fr.time_base or tb)
                            if round(fs * 1e6) >= target_us:
                                return self._encode(
                                    fr.to_ndarray(format="bgr24"), quality, scale)
                    except av.InvalidDataError:
                        continue
            finally:
                cont.close()
        except (av.FFmpegError, ValueError):
            return None
        return None

    def metadata(self) -> dict:
        return _index_meta(self._ensure_index())


# --- регистр провайдеров ---
_providers: "Dict[str, _Provider]" = {}
_providers_lock = threading.Lock()


# --- счётчики исходов задач (наблюдаемость churn'а, VDO) ---
_STAT = {"landed": 0, "empty": 0, "error": 0, "dropped_stale": 0}
_STAT_LOCK = threading.Lock()


def _stat_inc(name: str) -> None:
    with _STAT_LOCK:
        _STAT[name] = _STAT.get(name, 0) + 1
# Лимиты CACHE_GOPS/CACHE_MB — машинные (на все провайдеры сразу): иначе
# N юзеров × лимит бесконтрольно растят RAM, а idle-юзер держит своё вечно
# (его провайдер ничего не кладёт → ничего не чистит), выжимая активного.
# Recency — здесь (path, key) -> monotonic; per-provider OrderedDict больше
# не двигаем (остался обычным dict по сути). Порядок блокировок: _ACCESS
# — всегда листовой (после _ilock или без локов); _providers_lock -> _ilock.
_ACCESS: dict = {}
_ACCESS_LOCK = threading.Lock()


def _touch(path: str, key: tuple) -> None:
    """Отметить обращение к записи кэша (листовой лок)."""
    with _ACCESS_LOCK:
        _ACCESS[(path, key)] = time.monotonic()


def _evict_global() -> None:
    """Вытеснять старейшие GOP всех провайдеров, пока кэш в лимитах.

    Висячие указатели (запись тронули после claim, но снесли до pop'а;
    провайдер закрыт) терпятся: отсутствие ключа — пропуск без учёта.
    Горячая запись, снесённая гонкой, молча передекодируется по спросу.
    """
    while True:
        cached = _BUDGET.cached_bytes()
        with _providers_lock:
            total_gops = sum(len(p._cache) for p in _providers.values())
        if total_gops <= CACHE_GOPS and cached <= (CACHE_MB << 20):
            return
        with _ACCESS_LOCK:
            if not _ACCESS:
                return
            victim = min(_ACCESS, key=lambda r: _ACCESS[r])
            _ACCESS.pop(victim, None)
        vpath, vkey = victim
        with _providers_lock:
            prov = _providers.get(vpath)
        if prov is None:
            continue
        with prov._ilock:
            frames = prov._cache.pop(vkey, None)
            size = prov._gop_sizes.pop(vkey, 0) if frames is not None else 0
        if size:
            _BUDGET.evict_cached(size)


def _survey_file(path: str) -> Optional[tuple]:
    """Идентичность файла (размер, mtime_ns); None — файла нет/не читается.

    Ручная замена файла под тем же именем видна только так: провайдеры
    и индексы, закешированные по пути, без сверки отдают stale наружу
    и вешают фоновую сборку (single-flight на путь уже отработал).
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _get_provider(path: str) -> _Provider:
    with _providers_lock:
        p = _providers.get(path)
        if p is not None and not p._same_file():
            # Файл подменили вручную (мимо API, без close_source): старый
            # объект сиротеем вместе с его задачами/кэшем (им poisoning
            # нового не грозит), дальше работает свежий провайдер.
            p = None
        if p is None:
            p = _Provider(path)
            _providers[path] = p
        return p


def get_frame_jpeg(path: str, index: int, *, quality: int = JPEG_QUALITY,
                   scale: float = FRAME_SCALE, want_info: bool = False):
    """Возвращает (jpeg_bytes, mime) для кадра по индексу или (None, None).

    ``quality`` — качество JPEG; ``scale`` — масштаб кадра (0.05..1.0):
    даунскейл применяется до энкода, кадр уходит клиенту уже уменьшенным.
    ``want_info=True`` — третьим элементом вернуть info {source, abandoned}.
    """
    jpeg, info = _get_provider(path).get_frame(index, quality, scale)
    if want_info:
        return (jpeg, "image/jpeg", info) if jpeg else (None, None, info)
    return (jpeg, "image/jpeg") if jpeg else (None, None)


def warm_gop(path: str, index: int = 0, quality: int = JPEG_QUALITY,
             scale: float = FRAME_SCALE) -> None:
    """Прогреть GOP кадра в фоне (к открытию редактора): без ожидания.

    Без готового индекса — пропуск (индекс строится фоном отдельно).
    Никогда не бросает исключения (fire-and-forget).
    """
    try:
        prov = _get_provider(path)
        # Открытие редактора — намерение смотреть: штампуем спрос, иначе
        # idle-аборт прибьёт прогрев в первые же микросекунды (ждунов нет,
        # спрос stale) — и прогрев к открытию не работал бы вообще.
        prov._note_demand()
        idx = prov._index_if_ready()
        if idx is None or not 0 <= index < idx.total:
            return
        g = idx.gop_of(index)
        if g is None:
            return
        prov._task_for(g, quality, scale, prov._walk_direction_peek())
    except Exception:  # noqa: BLE001 — прогрев best-effort
        pass


def get_metadata(path: str) -> dict:
    return _get_provider(path).metadata()


def index_pts_unreliable(path: str) -> bool:
    """Метки времени файла недостоверны (пакеты без PTS, напр. AVI+B-кадры).

    Таким файлам отбор экспорта — по счётчику n (ординалы = UI-индексы =
    порядок выдачи декодера, доказан 1-в-1), а не по меткам: значения
    гадаются каждым декодером по-своему (системный ±1 кадр).
    """
    return bool(_get_provider(path)._ensure_index().pts_unreliable)


def get_visible_pts(path: str) -> list:
    """PTS видимых кадров (мкс, display-порядок) — для t-диапазонов экспорта.
    видят ffmpeg-select и OpenCV. Внутри движок работает в сырой шкале
    (см. _Index.start_offset_us) — наружу сырые значения не отдаются,
    иначе границы экспорта уезжают на start_time (тихо или с ошибкой).

    Блокирует до готовности индекса (к моменту экспорта он уже собран
    валидацией). Возвращает обычный list (копия внутреннего массива).
    """
    idx = _get_provider(path)._ensure_index()
    off = idx.start_offset_us
    if not off:
        return list(idx.visible_pts)
    return [v - off for v in idx.visible_pts]


def get_gop_starts(path: str) -> list:
    """Начала GOP (видимые индексы) — кандидаты на копирование без пересжатия.

    Копировать поток можно только с ключевого кадра. Файлам с
    недостоверными метками (pts_unreliable) не доверяем: границы групп
    там гадаются декодером, поэтому отдаём пустой список — экспорт идёт
    пересжатием. Сами начала GOP копирование не разрешают: контейнер и
    B-кадры проверяет ``copy_stream_safe``.
    """
    idx = _get_provider(path)._ensure_index()
    if idx.pts_unreliable:
        return []
    return list(idx.bounds[:-1])


# MP4-семейство переживает копирование и с B-кадрами: счётчик -frames:v
# отдаёт ровно выбранное число кадров. MKV/AVI с B-кадрами копирование
# сдвигает выход (проверено: старт с кадра 0 / лишние кадры), поэтому
# там копируем только потоки без B-кадров.
_COPY_ANY_B_EXTS = (".mp4", ".mov", ".m4v")
_COPY_NO_B_EXTS = (".mkv", ".avi")


def _has_b_frames(path: str) -> bool:
    """Есть ли B-кадры в видеопотоке; неизвестность трактуем как «есть»."""
    try:
        cont = av.open(path)
    except Exception:
        return True
    try:
        return bool(cont.streams.video[0].codec_context.has_b_frames)
    except Exception:
        return True
    finally:
        cont.close()


def copy_stream_safe(path: str) -> bool:
    """Можно ли копировать поток файла без пересжатия.

    Кроме контейнера проверяются два условия, от которых зависит
    точность границ:

    * PTS достоверны (``pts_unreliable``): иначе seek/границы гадаются;
    * для MKV/AVI нет B-кадров: иначе выход копирования начинается не с
      выбранного кадра или содержит лишние кадры.

    Неизвестный контейнер — всегда пересжатие: тихая оптимизация не
    должна менять содержимое нарезки.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext not in _COPY_ANY_B_EXTS and ext not in _COPY_NO_B_EXTS:
        return False
    idx = _get_provider(path)._ensure_index()
    if idx.pts_unreliable:
        return False
    if ext in _COPY_ANY_B_EXTS:
        return True
    return not _has_b_frames(path)


logger = logging.getLogger(__name__)

# Фоновая сборка индексов: путь -> поток уже запущен. При ошибке сборки
# путь убирается из множества (повтор разрешён), а текст ошибки запоминается
# (список показывает такую задачу как битую, а не вечно индексирующуюся).
# Битый файл падает быстро (на av.open), поэтому шторма потоков нет.
_BG_INDEX_LOCK = threading.Lock()
_BG_INDEX_STARTED: "set[str]" = set()
# Реестр неудачных сборок: путь -> (снимок содержимого, текст ошибки).
# Привязка к содержимому (размер+mtime): файл подменили — прежняя ошибка
# к нему не относится. По одному пути ошибка протухала бы после замены
# файла: задача осталась бы «битой» при живом файле (диск — источник
# истины, память — только кэш).
_BG_INDEX_FAILED: "Dict[str, Tuple[Tuple[int, int], str]]" = {}


def _bg_index_threads() -> int:
    """Лимит одновременных фоновых сборок индекса (env VC_INDEX_BG_THREADS).

    Каждая сборка читает файл целиком: на HDD несколько одновременных
    сборок забивают диск, и первый кадр открытой задачи ждёт минутами.
    По умолчанию лимита нет — SSD параллельные сборки не мешают.
    0 (и мусор в env) — без лимита: не ломаем лучшие SSD-сценарии.
    """
    raw = os.environ.get("VC_INDEX_BG_THREADS")
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("VC_INDEX_BG_THREADS=%r не число — фоновые сборки "
                       "без лимита", raw)
        return 0


#: Семафор на _bg_index_build; None — сборки без ограничения.
_BG_INDEX_SEM: Optional[threading.BoundedSemaphore] = None
_threads = _bg_index_threads()
if _threads > 0:
    _BG_INDEX_SEM = threading.BoundedSemaphore(_threads)


class _DecodeCancelled(Exception):
    """Путь удалён посреди декода: бросаем работу, хендлы закрываются.

    Не ошибка файла и не повод для broken-записи/варнингов — задача
    просто исчезла. Проглатывается на границах (bg-сборка, валидация,
    _finish_task), ждуны получают None через обычный путь.
    """


# Поколения отмены путей: abspath -> счётчик. Удаление workspace бампит
# счётчик; in-flight декоды снимают поколение на старте и сверяются на
# каждом пакете. Привязка к пути, а не к файлу, безопасна: новая заливка
# под тем же именем снимает уже новое поколение и не задевается.
_CANCEL_GEN: "Dict[str, int]" = {}
_CANCEL_LOCK = threading.Lock()


def _cancel_gen(path: str) -> int:
    with _CANCEL_LOCK:
        return _CANCEL_GEN.get(os.path.abspath(path), 0)


def cancel_path(path: str) -> None:
    """Пометить путь удалённым: in-flight декоды прервутся на ближайшем
    пакете и закроют контейнеры (освобождая файлы для rmdir на FUSE)."""
    if not path:
        return
    with _CANCEL_LOCK:
        key = os.path.abspath(path)
        _CANCEL_GEN[key] = _CANCEL_GEN.get(key, 0) + 1


def _cancelled(key: str, gen: int) -> bool:
    with _CANCEL_LOCK:
        return _CANCEL_GEN.get(key, 0) != gen


def _index_meta(idx: _Index) -> dict:
    return {
        "width": idx.width,
        "height": idx.height,
        "total_frames": idx.total,
        "packet_frames": idx.packet_total,
        "skipped_frames": idx.skipped,
        "fps": idx.fps,
    }


def ensure_index_background(path: str) -> None:
    """Построить индекс файла в фоне (один раз на путь; демон-поток)."""
    key = os.path.abspath(path)
    if index_error(key) is not None:
        # Файл уже падал с тем же содержимым — не долбим заново (на
        # многогигабайтном битом файле каждая попытка — это чтение
        # гигабайтов впустую). Сменили файл — отпечаток изменится, и
        # сборка пойдёт заново.
        return
    with _BG_INDEX_LOCK:
        if key in _BG_INDEX_STARTED:
            return
        _BG_INDEX_STARTED.add(key)
    threading.Thread(target=_bg_index_build, args=(key,), daemon=True).start()


def _bg_index_build(key: str) -> None:
    try:
        # Лимит параллельных сборок: каждая читает файл целиком, на HDD
        # горсть сборок забивает диск и кадры открытых задач ждут.
        # Ожидание семафора — в потоке сборки (не в вызывающем): очередь
        # честная, single-flight реестр под неё не удерживается, поэтому
        # повторный ensure_index_background для того же пути всё ещё no-op.
        sem = _BG_INDEX_SEM
        if sem is not None:
            sem.acquire()
        try:
            _get_provider(key)._ensure_index(background=True)
        finally:
            if sem is not None:
                sem.release()
        with _BG_INDEX_LOCK:
            _BG_INDEX_FAILED.pop(key, None)
            # Single-flight — только на время сборки: готовый индекс
            # memoized, повторный ensure дешёвый, а вечный пин _BG_INDEX_STARTED
            # запрещал бы пересборку после ручной замены файла.
            _BG_INDEX_STARTED.discard(key)
    except _DecodeCancelled:
        # Путь удалён посреди сборки: тихо, без broken-записи и варнингов.
        # Повтор разрешён (перезаливка под тем же именем снимает уже новое
        # поколение и не задевается).
        with _BG_INDEX_LOCK:
            _BG_INDEX_STARTED.discard(key)
    except Exception as e:  # noqa: BLE001 — битый файл: запомнить ошибку
        logger.warning("background index failed: %s (%r)", key, e)
        stamp = content_stamp(key)
        with _BG_INDEX_LOCK:
            _BG_INDEX_STARTED.discard(key)
            if stamp is not None:
                _BG_INDEX_FAILED[key] = (
                    stamp, f"{type(e).__name__}: {e}"[:300])


def content_stamp(path: str) -> Optional[Tuple[int, int]]:
    """Отпечаток содержимого файла (размер, mtime): версия файла.

    None — файла нет (удалили/переехали): к такой версии ошибка не
    привязывается.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def index_error(path: str) -> Optional[str]:
    """Текст ошибки фоновой сборки индекса (None — нет ошибки).

    Ошибка относится к конкретному содержимому файла: подменили файл —
    прежняя ошибка больше не его (иначе починка файла не снимала бы
    поломку задачи до перезапуска процесса).
    """
    key = os.path.abspath(path)
    with _BG_INDEX_LOCK:
        rec = _BG_INDEX_FAILED.get(key)
    if rec is None:
        return None
    stamp, text = rec
    if stamp != content_stamp(key):
        return None
    return text


def try_get_metadata(path: str) -> Optional[dict]:
    """Метаданные без долгого ожидания: быстрый путь (in-memory или
    дисковый кэш) либо None + запуск фоновой сборки.

    Полный проход demux+decode (минуты на сотнях мегабайт) никогда не
    выполняется в этом вызове — для него есть фон.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    with _INDEX_CACHE_LOCK:
        idx = _INDEX_CACHE.get(key)
        if idx is not None:
            _INDEX_CACHE.move_to_end(key)
            return _index_meta(idx)
    # Дисковый кэш валиден? Тогда сборка — это быстрый парс JSON.
    if _cache_load(path, st.st_size, st.st_mtime_ns) is not None:
        try:
            return _index_meta(_build_index(path))
        except Exception:  # noqa: BLE001 — ниже уйдёт в фон
            pass
    ensure_index_background(path)
    return None


def close_source(path: str) -> None:
    with _providers_lock:
        _providers.pop(path, None)
    # Чистим глобальный LRU от записей ушедшего провайдера, иначе
    # висячие указатели вечно занимают место в _ACCESS.
    with _ACCESS_LOCK:
        for rec in [r for r in _ACCESS if r[0] == path]:
            _ACCESS.pop(rec, None)


def _any_waiters() -> bool:
    """Хоть одна задача хоть одного провайдера сейчас ожидается клиентом.

    Честный сигнал живого спроса для гейта цепочек: пока кадры реально
    ждут, дальняя спекуляция запрещена (CPU — demand-стриму). Порядок
    блокировок как в cache_usage: _providers_lock -> _ilock.
    """
    with _providers_lock:
        provs = list(_providers.values())
    for p in provs:
        with p._ilock:
            for t in p._tasks.values():
                if t.waiters > 0:
                    return True
    return False


def _global_demand_hot() -> bool:
    """Есть ли живой спрос где-либо: ждуны задач или свежие обращения.

    Гейт фоновой сборки индекса: пока кто-то смотрит/ждёт кадры, новые
    сегменты декода не запускаем — CPU отдаём воспроизведению, иначе
    холодные GOP тормозят на минуты (см. висы при индексации 14 ГБ).
    Порядок блокировок как в _any_waiters: _providers_lock -> _ilock.
    """
    with _providers_lock:
        provs = list(_providers.values())
    now = time.monotonic()
    for p in provs:
        with p._ilock:
            for t in p._tasks.values():
                if t.waiters > 0:
                    return True
            if now - p._last_demand <= PREFETCH_IDLE_S:
                return True
    return False


def _path_demand_hot(path: str) -> bool:
    """Есть ли живой спрос на конкретный файл (ждуны или свежее обращение).

    Ждущая сборка по требованию — тоже спрос: она держит _build_lock, и
    припаркованная фоновая сборка этого файла обязана ехать, иначе они
    ждут друг друга (валидация против тёплого превью).
    """
    key = os.path.abspath(path)
    with _providers_lock:
        p = _providers.get(path)
        if p is None:
            p = _providers.get(key)
    if p is None:
        return False
    now = time.monotonic()
    with p._ilock:
        if p._fg_waiters > 0:
            return True
        if now - p._last_demand <= PREFETCH_IDLE_S:
            return True
        return any(t.waiters > 0 for t in p._tasks.values())


def _index_should_pause(path: str, background: bool) -> bool:
    """Пауза сегментов сборки индекса.

    Фоновая сборка уступает чужому живому спросу, но не собственному:
    как только эту задачу открыли и ждут её кадр, сборка обязана ехать —
    иначе чужое воспроизведение держит первый кадр вечно (голодание).
    Сборка по требованию не уступает вовсе.
    """
    return background and not _path_demand_hot(path) and _global_demand_hot()


def _demand_fresh() -> bool:
    """Хоть один провайдер получал спрос в окне PREFETCH_IDLE_S.

    Второй (наряду с отсутствием ждунов) гейт цепочек: редактор закрыт
    или пауза дольше IDLE — дальняя спекуляция стоит, иначе после ухода
    пользователя цепочки каскадом декодировали бы файл до конца.
    """
    now = time.monotonic()
    with _providers_lock:
        provs = list(_providers.values())
    for p in provs:
        if now - p._last_demand <= PREFETCH_IDLE_S:
            return True
    return False


# --- runtime-настройка кэша GOP ---
CACHE_GOPS_MIN, CACHE_GOPS_MAX = 1, 1024
CACHE_MB_MIN, CACHE_MB_MAX = 16, 16384


def cache_caps() -> dict:
    """Текущие лимиты кэша GOP (могут меняться в runtime)."""
    return {"gops": CACHE_GOPS, "mb": CACHE_MB}


def tuning_info() -> dict:
    """Железо, автотюн и источник каждого лимита (auto/env/runtime)."""
    return {"ncpu": _NCPU, "ram_mb": _RAM_MB, "auto": dict(_AUTO),
            "source": dict(_TUNE_SOURCE)}


def debug_snapshot() -> dict:
    """Снимок состояния движка для диагностики зависших запросов.

    Только чтение (без мутаций): потоки пулов, очередь, семафоры,
    задачи с ждунами, возраст спроса, Python-стеки (faulthandler).
    """
    import faulthandler
    import io
    now = time.monotonic()
    with _providers_lock:
        provs = list(_providers.items())
    sources = []
    for path, p in provs:
        with p._ilock:
            tasks = []
            for key, t in p._tasks.items():
                with t._lock:
                    tasks.append({
                        "gop": key[0], "q": key[1], "s": key[2],
                        "id": id(t) % 100000, "age_s": round(now - t.born, 1),
                        "waiters": t.waiters,
                        "done": t.done, "frames": len(t.frames),
                        "puts": t.puts,
                        "spec": t.speculative, "gen": t.gen,
                        "abandoned": t.abandoned,
                        "holds_slot": t.holds_demand_slot,
                        "error": repr(t.error)[:120] if t.error else None,
                    })
            scheduled = [k[0] for k in p._scheduled]
            cache_keys = [k[0] for k in p._cache]
        sources.append({
            "path": path.replace("\\", "/").split("/")[-2:],
            "gen": p._gen,
            "walkdir": p._walk_dir,
            "demand_age_s": round(now - p._last_demand, 1),
            "demand_slots_free": p._demand_sem._value,
            "tasks": tasks,
            "scheduled_gops": scheduled,
            "cached_gops": cache_keys,
        })
    buf = io.StringIO()
    try:
        faulthandler.dump_traceback(file=buf)
        stacks = buf.getvalue()
    except Exception as e:  # noqa: BLE001
        stacks = f"unavailable: {e}"
    return {
        "now": now,
        "task_outcomes": dict(_STAT),
        "decode_pool": {
            "threads": len(_DECODE_POOL._threads),
            "queued": _DECODE_POOL._work_queue.qsize(),
            "max": _DECODE_POOL._max_workers,
        },
        "prefetch_pool": {
            "threads": len(_PREFETCH_POOL._threads),
            "queued": _PREFETCH_POOL._work_queue.qsize(),
            "max": _PREFETCH_POOL._max_workers,
        },
        "heavy_slots_free": _HEAVY._value,
        "budget": {"transient": _BUDGET._transient,
                   "cached": _BUDGET._cached,
                   "limit": _BUDGET._limit},
        "sources": sources,
        "stacks": stacks,
    }


def cache_usage() -> dict:
    """Фактическое заполнение кэша по всем провайдерам + разбивка."""
    with _providers_lock:
        provs = list(_providers.items())
    gops = 0
    per_source = {}
    for path, p in provs:
        with p._ilock:
            n = len(p._cache)
            mb = round(sum(p._gop_sizes.values()) / (1 << 20), 1)
        gops += n
        if n:
            # Два последних компонента пути: basename'ы сталкиваются
            # (source.mp4 в каждом workspace), полный путь — шумный.
            short = "/".join(path.replace("\\", "/").split("/")[-2:])
            per_source[short] = {"gops": n, "mb": mb}
    return {
        "gops": gops,
        "gops_cap": CACHE_GOPS,
        "mb": round(_BUDGET.cached_bytes() / (1 << 20), 1),
        "mb_cap": CACHE_MB,
        "sources": len(provs),
        "per_source": per_source,
    }


def set_cache_caps(*, gops: Optional[int] = None,
                   mb: Optional[int] = None) -> dict:
    """Сменить лимиты кэша GOP без рестарта (ValueError — вне диапазона).

    Уменьшение лимита тут же вытесняет лишнее (LRU по всем провайдерам);
    увеличение просто поднимает потолок. Транзитные декоды дорабатывают
    как есть и под новый лимит не подгоняются.
    """
    global CACHE_GOPS, CACHE_MB
    if gops is None and mb is None:
        raise ValueError("нужен хотя бы один из параметров: gops, mb")
    if gops is not None:
        gops = int(gops)
        if not CACHE_GOPS_MIN <= gops <= CACHE_GOPS_MAX:
            raise ValueError(
                f"gops вне диапазона {CACHE_GOPS_MIN}..{CACHE_GOPS_MAX}")
        CACHE_GOPS = gops
        _TUNE_SOURCE["VC_GOP_CACHE_GOPS"] = "runtime"
    if mb is not None:
        mb = int(mb)
        if not CACHE_MB_MIN <= mb <= CACHE_MB_MAX:
            raise ValueError(
                f"mb вне диапазона {CACHE_MB_MIN}..{CACHE_MB_MAX}")
        CACHE_MB = mb
        _BUDGET.set_limit(mb << 20)
        _TUNE_SOURCE["VC_GOP_CACHE_MB"] = "runtime"
    _evict_global()
    return cache_caps()