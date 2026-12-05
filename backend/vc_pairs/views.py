# -*- coding: utf-8 -*-
"""Workspace views: список, детали, кадры, метаданные, создание/удаление.

Никакой БД и никакого DRF — всё через workspace.py + frame_provider.

Создание/удаление workspace — операции файловой системы. Их реализация живёт
в автономной обвязке (``videocutter.standalone.workspace``); здесь — тонкий
HTTP-слой и работа с процессным реестром workspace-ов (кэш Django-процесса).
"""

import errno
import json
import logging
import os
import threading
import time

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_http_methods

import export_access
import project_meta
import priority
import task_meta
import workspace as ws_module
from export_ledger import LEDGER
from videocutter.standalone import workspace as ws_fs
from vc_pairs import frame_provider
from workspace import (
    bump_updated_at,
    get_workspace,
    get_workspace_detail,
    list_workspaces,
    list_workspaces_status,
    scan_workspaces,
)


def _ws_404(name: str) -> JsonResponse:
    return JsonResponse({"error": f"Workspace '{name}' не найден"}, status=404)


logger = logging.getLogger(__name__)


def _slow_frame_log_s() -> float:
    """Порог журнала медленных кадров (env VC_FRAME_SLOW_LOG_S, сек).

    Мусор и неположительные значения — 5 с: опечатка в env не должна
    ронять импорт сервиса и не должна включать журнал на каждом кадре.
    """
    raw = os.environ.get("VC_FRAME_SLOW_LOG_S")
    if not raw:
        return 5.0
    try:
        value = float(raw)
    except ValueError:
        logger.warning("VC_FRAME_SLOW_LOG_S=%r не число — порог 5.0 с", raw)
        return 5.0
    if value <= 0:
        logger.warning("VC_FRAME_SLOW_LOG_S=%r <= 0 — порог 5.0 с", raw)
        return 5.0
    return value


#: Кадр дольше порога (сек) — предупреждение в журнал (env
#: VC_FRAME_SLOW_LOG_S). Диагностика медленного хранения: на HDD первый
#: кадр свежей задачи может ждать сборку индекса — надо видеть это в логах.
_SLOW_FRAME_LOG_S = _slow_frame_log_s()


#: Нет места/доступа при записи видео (507 Insufficient Storage, RFC 4918).
HTTP_INSUFFICIENT_STORAGE = 507


def _storage_message(e: OSError) -> str:
    """Человеческий текст сбоя записи (без HTTP-обёртки)."""
    if e.errno == errno.ENOSPC:
        return "Нет места на диске: освободите место и повторите загрузку"
    return f"Не удалось сохранить видео: {e}"


def _storage_error(e: OSError) -> JsonResponse:
    """Человеческий ответ вместо голого 500 при сбоях записи на диск."""
    return JsonResponse(
        {"error": _storage_message(e)}, status=HTTP_INSUFFICIENT_STORAGE)


def _stamp_opened(name: str) -> None:
    """Штамп последнего открытия редактора."""
    ws = get_workspace(name)
    if ws is None:
        return
    try:
        meta = task_meta.load(ws.path)
        meta["last_opened_at"] = task_meta.now_iso()
        task_meta.save(ws.path, meta)
    except Exception:  # noqa: BLE001 — штамп не роняет detail
        pass


# Удаление: попыток и пауза между ними (FUSE + открытые хендлы).
_DELETE_ATTEMPTS = 4
_DELETE_RETRY_DELAY = 2.0


def _flag(value) -> bool:
    """Query-флаг: ``1/true/yes/on`` (пустое и мусор — False)."""
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _active_jobs_for(*targets: str):
    """Активные операции по целям ``kind:id`` без дублей."""
    import vc_jobs

    jobs = {}
    for target in targets:
        for job in vc_jobs.active_jobs(target=target):
            jobs[job.id] = job
    return list(jobs.values())


def _job_entry(job) -> dict:
    label = job.type
    try:
        import vc_jobs

        scheduler = vc_jobs.peek_scheduler()
        job_type = scheduler.registry.get(job.type) if scheduler else None
        if job_type is not None:
            label = job_type.label
    except Exception:  # noqa: BLE001 — подпись не должна ломать 409
        pass
    return {
        "id": job.id,
        "type": job.type,
        "label": label,
        "status": job.display_status,
    }


def _active_jobs_response(jobs) -> JsonResponse:
    return JsonResponse(
        {"error": "Задача занята фоновой операцией",
         "active_jobs": [_job_entry(job) for job in jobs]},
        status=409)


def _cancel_active_jobs(jobs) -> None:
    """Просит планировщик остановить операции (force-удаление)."""
    import vc_jobs

    scheduler = vc_jobs.peek_scheduler()
    if scheduler is None:
        return
    for job in jobs:
        try:
            scheduler.cancel(job.id)
        except KeyError:
            continue
        except Exception:  # noqa: BLE001 — операция уже завершилась
            continue


@require_http_methods(["GET", "POST"])
def workspace_list(request):
    """GET — список workspace-ов; POST — создать workspace из загруженного видео.

    GET-фильтр ``?project=<pid>`` — только задачи проекта; ``project=none``
    — standalone (без проекта); без параметра — все задачи.
    ``?light=1`` — только волатильное состояние (тик без TSV: готовность,
    прогресс, экспорт, mtime, broken); клиент мержит в нарисованные строки.
    """
    if request.method == "GET":
        if request.GET.get("light") == "1":
            return JsonResponse(list_workspaces_status(), safe=False)
        items = list_workspaces()
        pid = request.GET.get("project")
        if pid is not None:
            want = None if pid in ("none", "") else pid
            items = [w for w in items if w.get("project_id") == want]
        return JsonResponse(items, safe=False)
    return _workspace_upload(request)


@require_http_methods(["GET", "PATCH", "DELETE"])
def workspace_detail(request, workspace_id: str):
    """GET — detail workspace; PATCH — переименовать; DELETE — безвозвратно удалить."""
    if request.method == "GET":
        _stamp_opened(workspace_id)
        data = get_workspace_detail(workspace_id)
        if data is None:
            return _ws_404(workspace_id)
        # Прогрев первой GOP к открытию редактора (фон, без ожидания).
        ws = get_workspace(workspace_id)
        if ws is not None:
            try:
                from vc_jobs.builtin_system import ensure_task_ready

                ensure_task_ready(workspace_id)
            except Exception:  # noqa: BLE001 — очередь не блокирует открытие
                logger.exception(
                    "Не удалось поставить проверку задачи %s", workspace_id)
            warm_path = ws.visualization or ws.original
            if warm_path:
                frame_provider.warm_gop(warm_path)
        return JsonResponse(data)
    if request.method == "PATCH":
        return _workspace_rename(request, workspace_id)
    return _workspace_delete(
        workspace_id, force=_flag(request.GET.get("force")))


def _validation_failed(name: str, message: str, path: str = "") -> None:
    """Провал проверки: broken-запись, только если задача ещё существует.

    Удалённую посреди проверки задачу молча отпускаем (иначе stale-ошибка
    всплывёт broken-записью у будущей задачи с тем же именем).

    ``path`` — файл, о котором ошибка: по нему список понимает, какую
    роль подсветить (источник/превью).
    """
    if get_workspace(name) is None:
        scan_workspaces()
        return
    ws_module.note_workspace_error(name, message, path)
    scan_workspaces()


def _workspace_for_validation(name: str):
    """Workspace для фоновой проверки, переживая гонку со сканом.

    Импорт кладёт папку атомарно, но параллельный скан мог начаться
    раньше и вернуть список без неё. Один промах не означает удаление:
    даём сканеру несколько шансов, иначе паспорт навсегда останется без
    ``created_at``.
    """
    ws = get_workspace(name)
    if ws is not None:
        return ws
    for _ in range(5):
        time.sleep(0.05)
        ws = get_workspace(name)
        if ws is not None:
            return ws
    return None


def _validate_workspace_async(name: str, join_default: bool = True) -> None:
    """Фоновая валидация после создания: индекс строится вне запроса.

    POST уже ответил 202 — минуты demux+decode здесь браузер не ждут.
    Успех — паспорт задачи; провал — broken-запись с текстом ошибки
    (задача видна в списке, молча не исчезает).

    ``join_default=False`` — при импорте бэкапа: привязка к проекту уже
    решена (override / из архива / standalone) и авто-перевес в ``default``
    не нужен — импорт не должен менять членство молча.
    """
    try:
        ws = _workspace_for_validation(name)
        if ws is None:
            return  # удалили раньше, чем проверили
        roles = [p for p in (ws.original, ws.visualization) if p]
        if not roles:
            raise ValueError("видео не распознано (расширение файла не видео)")
    except OSError as e:
        _validation_failed(name, _storage_message(e))
        return
    except Exception as e:  # noqa: BLE001 — любой сбой чтения = битый файл
        _validation_failed(name, f"Не удалось прочитать видео: {e}")
        return

    # Проверка ролей по очереди: сбой привязываем к файлу (по нему список
    # понимает, какую роль подсветить).
    for path in roles:
        try:
            meta = frame_provider.get_metadata(path)
        except frame_provider._DecodeCancelled:
            scan_workspaces()
            return
        except OSError as e:
            _validation_failed(name, _storage_message(e), path)
            return
        except Exception as e:  # noqa: BLE001 — любой сбой чтения = битый файл
            _validation_failed(name, f"Не удалось прочитать видео: {e}", path)
            return
        if not meta.get("total_frames"):
            _validation_failed(
                name, "Не удалось прочитать видео: видео не содержит кадров", path)
            return

    # Паспорт задачи: создание — единственное место рождения created_at.
    # Перечитываем: каталог могли удалить/пересоздать, пока шёл декод.
    ws = _workspace_for_validation(name)
    if ws is None:
        return
    ws_module.clear_workspace_error(name)
    try:
        # Пишем поверх уже накопленного (не затираем): миграция могла
        # привязать задачу к default, пока шла индексация.
        meta = task_meta.load(ws.path)
        if meta.get("created_at") is None:
            meta["created_at"] = task_meta.now_iso()
        if join_default and meta.get("project_id") is None and project_meta.exists(
                project_meta.DEFAULT_PROJECT_ID):
            # Свежая установка: задачи рождаются в default, пока проект
            # существует; явный detach делает следующие standalone.
            meta["project_id"] = project_meta.DEFAULT_PROJECT_ID
        task_meta.save(ws.path, meta)
    except Exception:  # noqa: BLE001 — паспорт не роняет создание
        pass
    scan_workspaces()


def _workspace_upload(request) -> JsonResponse:
    """Создаёт workspace из multipart-полей ``source``/``preview`` (или ``file``).

    Поля ``source``/``preview`` — файлы видео (роль задаётся полем); хотя бы
    одно обязательно. Файлы сохраняются с ролевыми именами ``source.<ext>`` /
    ``preview.<ext>`` (расширение сохраняется), оригинальное имя уходит в имя
    workspace. Опц. ``name``.

    Ответ 202: файлы записаны, проверка и индекс — в фоне (запись списка
    покажет indexing + прогресс); готовность — опросом списка/detail.
    """
    src_file = request.FILES.get("source") or request.FILES.get("file")
    pv_file = request.FILES.get("preview")
    if src_file is None and pv_file is None:
        return JsonResponse(
            {"error": "Не передан файл видео (поля 'source' и/или 'preview')"},
            status=400,
        )

    raw_name = request.POST.get("name") or ws_fs.default_workspace_name(
        (src_file if src_file is not None else pv_file).name
    )
    try:
        name = ws_fs.sanitize_workspace_name(raw_name)
    except ws_fs.InvalidWorkspaceError as e:
        return JsonResponse({"error": str(e)}, status=400)

    if get_workspace(name) is not None:
        return JsonResponse({"error": f"Workspace '{name}' уже существует"}, status=409)
    if name == project_meta.PROJECTS_DIRNAME:
        return JsonResponse(
            {"error": "Имя зарезервировано под реестр проектов"}, status=400)

    ws_module.note_creating(name)
    try:
        ws_fs.create_workspace_pair(
            ws_module.WORKSPACE_ROOT,
            name,
            source=(src_file, src_file.name) if src_file else None,
            preview=(pv_file, pv_file.name) if pv_file else None,
        )
    except ws_fs.WorkspaceExistsError as e:
        return JsonResponse({"error": str(e)}, status=409)
    except ws_fs.InvalidWorkspaceError as e:
        return JsonResponse({"error": str(e)}, status=400)
    except OSError as e:
        return _storage_error(e)
    finally:
        # Поток записан (или нет): дальше — видимый indexing либо откат.
        ws_module.clear_creating(name)

    # Дешёвый синхронный гейт: расширение распознано (без чтения
    # содержимого — только список каталога). Содержимое проверяет фон.
    ws = get_workspace(name)
    if ws is None or not (ws.original or ws.visualization):
        try:
            ws_fs.delete_workspace(ws_module.WORKSPACE_ROOT, name)
        except Exception:  # noqa: BLE001 — откат best-effort
            pass
        scan_workspaces()
        return JsonResponse(
            {"error": "видео не распознано (расширение файла не видео)"},
            status=400,
        )

    # Файлы записаны — дальше фон: валидация и индекс вне запроса
    # (минуты на гигабайтах браузер не ждёт). Ответ 202 + запись списка.
    scan_workspaces()
    threading.Thread(
        target=_validate_workspace_async, args=(name,), daemon=True,
    ).start()

    entry = next((w for w in list_workspaces() if w["id"] == name), None)
    return JsonResponse(entry or {"id": name}, status=202)


def _workspace_rename(request, name: str) -> JsonResponse:
    """PATCH: ``{"name": ...}`` — отображаемое имя (дубли разрешены, как
    task.name в CVAT, папка не двигается); ``{"id": ...}`` — переезд папки
    (id уникален, пути меняются — под работающим экспортом 409)."""
    try:
        payload = json.loads(request.body or "null")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Некорректный JSON"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse(
            {"error": 'Ожидался объект {"name": ...} и/или {"id": ...}'},
            status=400)

    ws = get_workspace(name)
    if ws is None:
        return _ws_404(name)

    display = payload.get("name")
    if display is not None:
        if not isinstance(display, str):
            return JsonResponse(
                {"error": "Отображаемое имя — строка"}, status=400)
        try:
            meta = task_meta.load(ws.path)
            meta["name"] = display
            task_meta.save(ws.path, meta)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)
        except OSError as e:
            return _storage_error(e)

    new_id = payload.get("id")
    if new_id is None:
        data = get_workspace_detail(name)
        return JsonResponse(data if data is not None else {"id": name})
    if not isinstance(new_id, str):
        return JsonResponse(
            {"error": "id задачи — строка"}, status=400)
    if new_id.strip() == project_meta.PROJECTS_DIRNAME:
        return JsonResponse(
            {"error": "Имя зарезервировано под реестр проектов"}, status=400)

    # Переезд под работающим ffmpeg убивает экспорт (пути захвачены
    # потоком): требуем дождаться завершения или отмены.
    if LEDGER.is_running(name):
        return JsonResponse(
            {"error": "Экспорт выполняется — дождитесь завершения или отмените его"},
            status=409,
        )
    try:
        renamed = ws_fs.rename_workspace(ws_module.WORKSPACE_ROOT, name, new_id)
    except ws_fs.WorkspaceExistsError as e:
        return JsonResponse({"error": str(e)}, status=409)
    except ws_fs.InvalidWorkspaceError as e:
        is_not_found = "не найден" in str(e)
        return JsonResponse({"error": str(e)}, status=404 if is_not_found else 400)

    if renamed != name:
        # Состояние и очередь экспорта переезжают вместе с задачей.
        LEDGER.rename(name, renamed)
        ws_module.rename_workspace_error(name, renamed)
        scan_workspaces()
    else:
        scan_workspaces()

    data = get_workspace_detail(renamed)
    return JsonResponse(data if data is not None else {"id": renamed})


def _workspace_delete(name: str, *, force: bool = False) -> JsonResponse:
    """Удаляет workspace и чистит процессные кэши (кадры, экспорт).

    Активная фоновая операция — повод отказать (409 со списком), пока не
    пришёл ``force``: тогда операции отменяются, а удаление продолжается.
    """
    ws = get_workspace(name)
    if ws is None:
        return _ws_404(name)

    jobs = _active_jobs_for(f"task:{name}")
    if jobs:
        if not force:
            return _active_jobs_response(jobs)
        _cancel_active_jobs(jobs)

    # 1. Останавливаем фоновую работу СНАЧАЛА: in-flight декоды/индекс
    #    прерываются на ближайшем пакете и закрывают хендлы — иначе rmdir
    #    падает на FUSE (ENOTEMPTY из-за открытых файлов).
    for path in {ws.original, ws.visualization}:
        if path:
            frame_provider.cancel_path(path)

    # Закрываем провайдеры кадров до удаления файлов.
    for path in {ws.original, ws.visualization}:
        if path:
            frame_provider.close_source(path)

    # Останавливаем фон экспорта (проверяется между фрагментами).
    if LEDGER.is_running(name):
        LEDGER.request_cancel(name)

    # На FUSE удаление при открытых хендлах (декод/префетч в полёте) оставляет
    # .fuse_hidden и роняет rmdir (ENOTEMPTY): повторяем с паузой, чтобы
    # in-flight декоды успели закрыть файлы. Причина всегда в ответе.
    last_err = None
    for _ in range(_DELETE_ATTEMPTS):
        try:
            ws_fs.delete_workspace(ws_module.WORKSPACE_ROOT, name)
            last_err = None
            break
        except ws_fs.InvalidWorkspaceError as e:
            return JsonResponse({"error": str(e)}, status=404)
        except OSError as e:
            last_err = e
            time.sleep(_DELETE_RETRY_DELAY)
    if last_err is not None:
        return JsonResponse(
            {"error": f"Не удалось удалить '{name}': {last_err}"}, status=500)

    LEDGER.forget(name, keep_cancel=True)
    ws_module.clear_workspace_error(name)

    scan_workspaces()
    return JsonResponse({"deleted": name})


@require_http_methods(["GET"])
def workspace_frame(request, workspace_id: str, index: int):
    """Возвращает JPEG кадра по индексу (0-based).

    Опциональные перс-параметры: ``quality`` (20..95) и ``scale`` (0.05..1.0) —
    масштаб и качество JPEG «на лету», для быстрого просмотра больших видео.
    """
    ws = get_workspace(workspace_id)
    if ws is None:
        return _ws_404(workspace_id)

    kind = request.GET.get("video", "visualization")
    path = ws.original if kind == "original" else (ws.visualization or ws.original)
    if not path:
        return JsonResponse({"error": "Видео не найдено в workspace"}, status=404)

    try:
        quality = frame_provider.QUALITY_MAX
        if request.GET.get("quality"):
            quality = min(frame_provider.QUALITY_MAX,
                          max(frame_provider.QUALITY_MIN, int(request.GET["quality"])))
        scale = 1.0
        if request.GET.get("scale"):
            scale = min(frame_provider.SCALE_MAX,
                        max(frame_provider.SCALE_MIN, float(request.GET["scale"])))
    except ValueError:
        return JsonResponse({"error": "Некорректные параметры quality/scale"}, status=400)

    t0 = time.monotonic()
    try:
        jpeg, mime, info = frame_provider.get_frame_jpeg(
            path, int(index), quality=quality, scale=scale, want_info=True)
    except frame_provider._DecodeCancelled:
        # Задача удалена посреди запроса кадра: ресурса уже нет.
        return JsonResponse({"error": "Видео удалено"}, status=404)
    if jpeg is None:
        meta = ws.metadata()
        return JsonResponse(
            {"error": f"Кадр {index} недоступен (всего кадров: {meta['total_frames']})"},
            status=404,
        )
    response = HttpResponse(jpeg, content_type=mime)
    # Наблюдаемость: источник кадра и время отдачи (диагностика stall'ов).
    response["X-Cache"] = info.get("source", "?")
    elapsed = time.monotonic() - t0
    response["X-Decode-Ms"] = str(int(elapsed * 1000))
    if elapsed >= _SLOW_FRAME_LOG_S:
        # Медленный кадр — это минуты сборки индекса или забитый HDD:
        # без этой строки на удалённом сервере не видно, что чинить.
        logger.warning(
            "медленный кадр workspace %s: индекс %s за %.2f с "
            "(source=%s, abandoned=%s)",
            workspace_id, index, elapsed, info.get("source", "?"),
            info.get("abandoned", False),
        )
    if info.get("abandoned"):
        response["X-Abandoned"] = "1"
    # Кадры неизменны в рамках сессии и параметров просмотра: браузер кэширует
    # сам и снимает нагрузку с бэкенда при перемотке назад (клиентский кэш — 60
    # кадров). URL кадра включает video_ver, поэтому замена файла меняет ключ.
    response["Cache-Control"] = "private, max-age=3600"
    return response


@require_http_methods(["GET"])
def debug_threads(request):
    """Снимок движка: пулы, очередь, семафоры, задачи, стеки (диагностика)."""
    return JsonResponse(frame_provider.debug_snapshot())


@require_http_methods(["GET", "POST"])
def cache_config(request):
    if request.method == "GET":
        return JsonResponse({
            "caps": frame_provider.cache_caps(),
            "usage": frame_provider.cache_usage(),
            "tuning": frame_provider.tuning_info(),
            # Приоритет сервиса: тяжёлое понижено (nice), система получает
            # процессор первой, ядра не резервируются.
            "nice": priority.current_nice(),
            # Диагностика прав exports: видно, дотянется ли чужой пользователь
            # до файлов. Предки хоста выше mount-точки задаются VC_ACCESS_ANCHOR.
            "export_access": export_access.report_for_root(
                ws_module.WORKSPACE_ROOT,
                anchor=os.environ.get("VC_ACCESS_ANCHOR") or None),
        })
    try:
        body = json.loads(request.body or "{}")
    except ValueError:
        return JsonResponse({"error": "Тело должно быть JSON"}, status=400)
    try:
        caps = frame_provider.set_cache_caps(
            gops=body.get("gops"), mb=body.get("mb"))
    except (ValueError, TypeError) as e:
        return JsonResponse({"error": str(e)}, status=400)
    return JsonResponse({"caps": caps, "usage": frame_provider.cache_usage()})


@require_http_methods(["GET"])
def upload_status(request, upload_id: str):
    """Прогресс приёма тела заливки: {received, total} байт.

    Клиент опрашивает, пока его XHR летит: бар серверного приёма
    продолжает бар отправки. Неизвестно/готово — 404 (считать готовым).
    """
    from vc_pairs.upload_handler import get_upload_progress, valid_upload_id

    if not valid_upload_id(upload_id):
        return JsonResponse({"error": "Некорректный upload_id"}, status=404)
    progress = get_upload_progress(upload_id)
    if progress is None:
        return JsonResponse({"error": "Загрузка не найдена"}, status=404)
    received, total = progress
    return JsonResponse({"received": received, "total": total})


@require_http_methods(["GET"])
def workspace_meta(request, workspace_id: str):
    """Метаданные workspace (без фрагментов)."""
    ws = get_workspace(workspace_id)
    if ws is None:
        return _ws_404(workspace_id)
    meta = ws.metadata()
    return JsonResponse({
        "id": workspace_id,
        "total_frames": meta["total_frames"],
        "width": meta["width"],
        "height": meta["height"],
        "fps": meta["fps"],
    })


# ─── Роли видео (source/preview): добавить, заменить, удалить, поменять ──────

def _drop_pending(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _entry_response(workspace_id: str) -> JsonResponse:
    entry = next((w for w in list_workspaces() if w["id"] == workspace_id), None)
    return JsonResponse(entry if entry is not None else {"id": workspace_id})


@require_http_methods(["POST", "DELETE"])
def workspace_video_role(request, workspace_id: str, role: str):
    """POST — добавить/заменить файл роли (multipart ``file``, опц. ``existing``).

    Django 4.2 не заполняет ``request.FILES`` для PUT/PATCH, поэтому аплоад
    выполняется методом POST (как и создание workspace).

    ``existing`` — роль, которой назначается прежний «нейтральный» файл при
    добавлении второго видео (сценарий: был один файл — теперь два).

    DELETE — убрать ролевой файл (нельзя оставить workspace без видео).
    """
    if role not in ws_fs.ROLES:
        return JsonResponse({"error": f"Неизвестная роль: {role!r}"}, status=400)

    ws = get_workspace(workspace_id)
    if ws is None:
        return _ws_404(workspace_id)

    if request.method == "POST":
        return _put_role(request, ws, role)
    return _delete_role(ws, role)


def _put_role(request, ws, role: str) -> JsonResponse:
    """Добавляет/заменяет файл роли или назначает роль существующему файлу.

    Два режима (нельзя передавать оба):
      * ``file`` (multipart) — новое видео; опционально ``existing``: роль,
        которой назначается прежний «нейтральный» файл при добавлении второго
        видео (сценарий: был один файл — теперь два);
      * ``assign=<имя файла>`` — назначить роль уже лежащему в workspace
        «неразмеченному» видео (unassigned) без новой загрузки.
    """
    assign = request.POST.get("assign")
    upload = request.FILES.get("file")
    existing = request.POST.get("existing")

    if assign is not None and upload is not None:
        return JsonResponse(
            {"error": "Нельзя передавать и 'assign', и загружаемый файл"}, status=400
        )

    if assign is not None:
        try:
            final = ws_fs.assign_role_file(
                ws_module.WORKSPACE_ROOT, ws.name, role, assign
            )
        except ws_fs.InvalidWorkspaceError as e:
            return JsonResponse({"error": str(e)}, status=400)
        self_closed = {ws.original, ws.visualization}
        ws.invalidate_videos()
        scan_workspaces()
        bump_updated_at(ws)
        for path in self_closed | {final}:
            if path:
                frame_provider.close_source(path)
        return _entry_response(ws.name)

    if upload is None:
        return JsonResponse({"error": "Не передан файл (поле 'file')"}, status=400)

    if existing is not None and existing not in ws_fs.ROLES:
        return JsonResponse(
            {"error": f"Неизвестная роль existing: {existing!r}"}, status=400
        )
    if existing == role:
        return JsonResponse(
            {"error": "existing должен быть ролью, противоположной добавляемой"},
            status=400,
        )

    before = {"source": ws.original, "preview": ws.visualization}

    # Загрузка во временный файл + валидация содержимого (не по расширению).
    tmp = ws_fs.make_upload_temp(ws_module.WORKSPACE_ROOT, ws.name)
    try:
        ws_fs.write_stream(upload, tmp)
        if not frame_provider.get_metadata(tmp).get("total_frames"):
            raise ValueError("видео не содержит кадров")
    except OSError as e:
        _drop_pending(tmp)
        return _storage_error(e)
    except Exception as e:  # noqa: BLE001 — любой сбой чтения = битый файл
        _drop_pending(tmp)
        return JsonResponse({"error": f"Не удалось прочитать видео: {e}"}, status=400)

    promoted = None
    try:
        if existing:
            promoted = ws_fs.promote_plain_video(
                ws_module.WORKSPACE_ROOT, ws.name, existing
            )
            if promoted is None:
                raise ws_fs.InvalidWorkspaceError(
                    "Нет нейтрального видео, чтобы назначить ему роль existing"
                )
        final = ws_fs.commit_role_upload(
            ws_module.WORKSPACE_ROOT, ws.name, role, tmp, upload.name
        )
    except ws_fs.InvalidWorkspaceError as e:
        _drop_pending(tmp)
        return JsonResponse({"error": str(e)}, status=400)
    except OSError as e:
        _drop_pending(tmp)
        return _storage_error(e)

    # Дропаем провайдеры кадров заменённых/удалённых/временных путей.
    for path in {before["source"], before["preview"], tmp, final, promoted}:
        if path:
            frame_provider.close_source(path)

    ws.invalidate_videos()
    scan_workspaces()
    bump_updated_at(ws)
    return _entry_response(ws.name)


def _delete_role(ws, role: str) -> JsonResponse:
    if ws.original == ws.visualization:
        return JsonResponse(
            {"error": "Нельзя удалить единственное видео workspace"}, status=400
        )
    old = ws.original if role == "source" else ws.visualization
    removed = ws_fs.remove_role_file(ws_module.WORKSPACE_ROOT, ws.name, role)
    if removed is None:
        return JsonResponse(
            {"error": f"Роль '{role}' не выделена явно файлом"}, status=400
        )
    if old and os.path.isfile(old):
        frame_provider.close_source(old)

    ws.invalidate_videos()
    scan_workspaces()
    bump_updated_at(ws)
    return _entry_response(ws.name)


@require_http_methods(["POST"])
def workspace_swap(request, workspace_id: str):
    """Меняет роли двух видео местами (source <-> preview)."""
    ws = get_workspace(workspace_id)
    if ws is None:
        return _ws_404(workspace_id)

    s_path, p_path = ws.original, ws.visualization
    if not s_path or not p_path or s_path == p_path:
        return JsonResponse(
            {"error": "Для смены ролей нужно два разных видео"}, status=400
        )

    # Промотируем неявные роли до явных, затем обмениваем файлы.
    try:
        if ws_fs.role_of_name(os.path.basename(s_path)) != "source":
            ws_fs.promote_plain_video(ws_module.WORKSPACE_ROOT, ws.name, "source")
        if ws_fs.role_of_name(os.path.basename(p_path)) != "preview":
            ws_fs.promote_plain_video(ws_module.WORKSPACE_ROOT, ws.name, "preview")
        ws_fs.swap_role_files(ws_module.WORKSPACE_ROOT, ws.name)
    except ws_fs.InvalidWorkspaceError as e:
        return JsonResponse({"error": str(e)}, status=400)

    for path in {s_path, p_path}:
        if path:
            frame_provider.close_source(path)

    ws.invalidate_videos()
    scan_workspaces()
    bump_updated_at(ws)
    return _entry_response(ws.name)
