import {
  type KeyboardEvent as ReactKeyboardEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  attachTask,
  assignWorkspaceVideo,
  bumpWorkspaceNonce,
  createProject,
  deleteProject,
  deleteWorkspace,
  detachTask,
  getJobsSummary,
  listProjects,
  removeWorkspaceVideo,
  renameProject,
  renameWorkspace,
  setTaskName,
  setWorkspaceVideo,
  swapVideos,
} from "../api";
import { VIDEO_ACCEPT, type Project, type VideoPair } from "../types";
import {
  uploadLabel,
  type UploadJob,
} from "../model/uploads";
import {
  aggregateMarkStats,
  markedFrameStats,
  markedLabel,
  type MarkStats,
} from "../model/markStats";
import { defectHint, isRoleBroken, projectDefects } from "../model/defects";
import { failureReason } from "../model/errors";
import { OperationsPanel } from "./OperationsPanel";
import type { OperationsPanelHandle } from "./OperationsPanel";
import { JobAction, JobFileAction } from "./JobActions";
import { formatPercent } from "../model/format";
import { pluralCount } from "../model/plural";
import { diffSync, type SyncSnapshot } from "../model/syncDiff";
import { StatusbarPreview } from "./StatusbarPreview";
import { LegendSwatch } from "./LegendSwatch";
import { PROGRESS_LEGEND, TIMELINE_LEGEND } from "./timelineLegend";
import { PairRowFrame } from "./PairRowFrame";
import { Popover } from "./Popover";
import { RoleField } from "./RoleFields";
import { Hint } from "./Hint";
import { FileButton } from "./FileButton";

interface Props {
  pairs: VideoPair[] | null;
  onSelect: (id: string) => void;
  onChanged: () => void;
  /** Тик фона: лёгкий статус (мерж), полный список — по необходимости. */
  onTick: () => void;
  /** Полное перечитывание списка задач с сервера (кнопка «синхронизация»). */
  onReload: () => Promise<VideoPair[]>;
  uploads: UploadJob[];
  onStartUpload: (name: string, files: { source?: File; preview?: File }) => void;
  onCancelUpload: (key: string) => void;
  onDismissUpload: (key: string) => void;
  onRenameUpload: (key: string, name: string) => void;
  onUpdateJob: (key: string, patch: Partial<UploadJob>) => void;
  onRemoveJob: (key: string) => void;
  /** Входной фильтр включён: показать «Выйти», иначе null. */
  onLogout: (() => void) | null;
  /** Адрес задаёт вкладку; undefined — вкладка из localStorage (адрес `/`). */
  tab?: Tab;
  /** Адрес задаёт фильтр проекта; undefined — фильтр из localStorage. */
  projectFilter?: string;
  /** Заметка из адреса (например, о несуществующей задаче). */
  notice?: string | null;
  onTabChange?: (tab: Tab) => void;
  onProjectOpen?: (id: string) => void;
  onProjectFilterChange?: (filter: string) => void;
}

function fileStem(filename: string): string {
  return filename.replace(/\.[^.]+$/, "");
}

/** Мета задачи в списке: «выделено K из N кадров (X%)»; без разметки — просто кадры. */
function taskStatsMeta(p: VideoPair): string {
  const label = markedLabel(markedFrameStats(p.fragments, p.total_frames));
  if (label) return label;
  return pluralCount(p.total_frames, "кадр", "кадра", "кадров");
}

type SortMode = "updated" | "created" | "opened" | "name";

type Tab = "tasks" | "projects" | "operations";

const SORT_KEY = "vc-sort";
const TAB_KEY = "vc-tab";

/** Режим фильтра по проекту (localStorage): все / без проекта / id проекта. */
const PROJ_KEY = "vc-project";
const PROJ_ALL = "__all__";
const PROJ_NONE = "__none__";

function readProjectFilter(): string {
  try {
    return window.localStorage.getItem(PROJ_KEY) ?? PROJ_ALL;
  } catch {
    return PROJ_ALL;
  }
}

function readSortMode(): SortMode {
  try {
    const v = window.localStorage.getItem(SORT_KEY);
    if (v === "created" || v === "opened" || v === "name" || v === "updated") return v;
  } catch {
    /* ignore */
  }
  return "updated";
}

function readTab(): Tab {
  try {
    const saved = window.localStorage.getItem(TAB_KEY);
    if (saved === "projects" || saved === "operations") return saved;
  } catch {
    /* ignore */
  }
  return "tasks";
}

function timeKey(s: string | null): number {
  if (!s) return Number.NEGATIVE_INFINITY;
  const t = Date.parse(s);
  return Number.isNaN(t) ? Number.NEGATIVE_INFINITY : t;
}

function sortPairs(pairs: VideoPair[], mode: SortMode): VideoPair[] {
  const arr = [...pairs];
  switch (mode) {
    case "name":
      return arr.sort((a, b) => a.id.localeCompare(b.id, "ru"));
    case "created":
      return arr.sort((a, b) => timeKey(b.created_at) - timeKey(a.created_at));
    case "opened":
      return arr.sort((a, b) => timeKey(b.last_opened_at) - timeKey(a.last_opened_at));
    case "updated":
    default:
      return arr.sort((a, b) => b.updated_at - a.updated_at);
  }
}

export function PairList({
  pairs,
  onSelect,
  onChanged,
  onTick,
  onReload,
  uploads,
  onStartUpload,
  onCancelUpload,
  onDismissUpload,
  onRenameUpload,
  onUpdateJob,
  onRemoveJob,
  onLogout,
  tab: tabProp,
  projectFilter: projectFilterProp,
  notice = null,
  onTabChange,
  onProjectOpen,
  onProjectFilterChange,
}: Props) {
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [nameTouched, setNameTouched] = useState(false);
  const [source, setSource] = useState<File | null>(null);
  const [preview, setPreview] = useState<File | null>(null);
  const [formError, setFormError] = useState("");

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editBusy, setEditBusy] = useState(false);
  const [editProgress, setEditProgress] = useState<number | null>(null);
  const [editName, setEditName] = useState("");
  const [editProject, setEditProject] = useState("");
  const [editError, setEditError] = useState("");

  const firstFile = source ?? preview;

  const [sortMode, setSortMode] = useState<SortMode>(readSortMode);
  const visible = pairs === null ? null : sortPairs(pairs, sortMode);

  // Статистика выделенных кадров по проектам: агрегат по готовым задачам.
  // Индексирующиеся не считаем — по ним ещё нет ни кадров, ни разметки.
  const projectStats = useMemo(() => {
    const byProject = new Map<string, MarkStats[]>();
    for (const p of pairs ?? []) {
      if (!p.project_id || p.indexing || !(p.total_frames > 0)) continue;
      const list = byProject.get(p.project_id) ?? [];
      list.push(markedFrameStats(p.fragments, p.total_frames));
      byProject.set(p.project_id, list);
    }
    const out = new Map<string, MarkStats>();
    byProject.forEach((list, pid) => out.set(pid, aggregateMarkStats(list)));
    return out;
  }, [pairs]);

  // Мета проекта: задачи и доля выделенных по его задачам (процент — только при разметке).
  const projectMeta = (p: Project): string => {
    const tasks = pluralCount(p.task_count, "задача", "задачи", "задач");
    const stats = projectStats.get(p.id);
    if (!stats || stats.total <= 0) return tasks;
    const label = markedLabel(stats);
    if (label) return `${tasks} · ${label}`;
    return `${tasks} · ${pluralCount(stats.total, "кадр", "кадра", "кадров")}`;
  };

  // ─── Вкладки (как в CVAT): задачи и проекты — отдельные экраны ────────
  const [tab, setTab] = useState<Tab>(() => tabProp ?? readTab());
  const tasksTabRef = useRef<HTMLButtonElement>(null);
  const projectsTabRef = useRef<HTMLButtonElement>(null);
  const operationsTabRef = useRef<HTMLButtonElement>(null);
  const [activeJobs, setActiveJobs] = useState<number | null>(null);

  // Бейдж вкладки: число активных операций. Пока они есть — опрос чаще;
  // в покое реже; во фоне не опрашиваем, возврат на вкладку — сразу.
  useEffect(() => {
    let alive = true;
    let timer: number | null = null;
    let active = false;

    const schedule = () => {
      if (!alive) return;
      timer = window.setTimeout(() => {
        void tick();
      }, document.hidden ? 15000 : active ? 2000 : 15000);
    };

    const tick = async () => {
      try {
        const summary = await getJobsSummary();
        if (!alive) return;
        active = summary.active > 0;
        setActiveJobs(summary.active);
      } catch {
        /* бейдж не критичен; следующий тик повторит */
      }
      schedule();
    };

    const onVisible = () => {
      if (document.hidden) return;
      if (timer !== null) window.clearTimeout(timer);
      void tick();
    };

    void tick();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      alive = false;
      if (timer !== null) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, []);

  // Адрес — источник правды, когда он задан (deep link, «Назад»).
  useEffect(() => {
    if (tabProp !== undefined) setTab(tabProp);
  }, [tabProp]);

  const pickTab = (t: Tab) => {
    setTab(t);
    try {
      window.localStorage.setItem(TAB_KEY, t);
    } catch {
      /* ignore */
    }
    onTabChange?.(t);
  };

  // Клавиатурный паттерн табов: одна вкладка в Tab-порядке, стрелки/Home/End
  // переключают и ведут фокус за собой.
  const onTabsKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    const order: Tab[] = ["projects", "tasks", "operations"];
    const i = order.indexOf(tab);
    let next: Tab | null = null;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") {
      next = order[(i + 1) % order.length];
    } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
      next = order[(i - 1 + order.length) % order.length];
    } else if (e.key === "Home") {
      next = order[0];
    } else if (e.key === "End") {
      next = order[order.length - 1];
    }
    if (next === null) return;
    e.preventDefault();
    pickTab(next);
    const refs = {
      tasks: tasksTabRef,
      projects: projectsTabRef,
      operations: operationsTabRef,
    };
    refs[next].current?.focus();
  };

  // ─── Проекты: реестр, фильтр списка, CRUD ────────────────────────────────
  const [projFilter, setProjFilter] = useState<string>(
    () => projectFilterProp ?? readProjectFilter(),
  );
  const [projects, setProjects] = useState<Project[] | null>(null);

  useEffect(() => {
    if (projectFilterProp !== undefined) setProjFilter(projectFilterProp);
  }, [projectFilterProp]);
  const [newProjectName, setNewProjectName] = useState("");
  const [projError, setProjError] = useState("");

  const loadProjects = useCallback(async (): Promise<Project[] | null> => {
    try {
      const items = await listProjects();
      setProjects(items);
      setProjError("");
      return items;
    } catch (e) {
      // Реестр не поднялся — список задач не должен упасть.
      setProjects((prev) => prev ?? []);
      setProjError((e as Error).message);
      return null;
    }
  }, []);

  useEffect(() => {
    loadProjects();
  }, [loadProjects]);

  // Состав задач изменился (удаление/создание/переименование, возврат из
  // редактора) — счётчики task_count протухли: перечитываем реестр. Ключ —
  // множество id: опросы прогресса индексации его не меняют и лишних
  // запросов не будят.
  const idsRef = useRef("");
  useEffect(() => {
    if (!pairs) return;
    const key = pairs
      .map((p) => p.id)
      .sort()
      .join("\0");
    if (key !== idsRef.current) {
      idsRef.current = key;
      loadProjects();
    }
  }, [pairs, loadProjects]);

  // ─── Синхронизация с диском ────────────────────────────────────────────
  // Сервис пересчитывает состояние из файлов при каждом запросе списка;
  // рассинхрон живёт только в браузере (снимок в state). Кнопка говорит
  // сервису: «посмотри на диск ещё раз» — и показывает, что изменилось.
  const [syncNote, setSyncNote] = useState<string | null>(null);
  const syncNoteTimerRef = useRef<number | null>(null);
  const operationsRef = useRef<OperationsPanelHandle>(null);
  const [syncing, setSyncing] = useState(false);
  const syncingRef = useRef(false);

  const showSyncNote = useCallback((text: string) => {
    setSyncNote(text);
    if (syncNoteTimerRef.current !== null) {
      window.clearTimeout(syncNoteTimerRef.current);
    }
    syncNoteTimerRef.current = window.setTimeout(() => {
      setSyncNote(null);
      syncNoteTimerRef.current = null;
    }, 8000);
  }, []);

  useEffect(
    () => () => {
      if (syncNoteTimerRef.current !== null) {
        window.clearTimeout(syncNoteTimerRef.current);
      }
    },
    [],
  );

  const syncNow = useCallback(async () => {
    if (syncingRef.current) return;
    syncingRef.current = true;
    setSyncing(true);
    try {
      // На вкладке операций общая кнопка обновляет не диск, а очередь:
      // отдельная кнопка внутри списка дублировала бы её и занимала строку.
      if (tab === "operations") {
        await operationsRef.current?.refresh();
        try {
          const summary = await getJobsSummary();
          setActiveJobs(summary.active);
        } catch {
          /* бейдж не критичен: список уже обновлён */
        }
        showSyncNote("Список операций обновлён");
        return;
      }
      const before: SyncSnapshot = {
        pairs: pairs ?? [],
        projects: projects ?? [],
      };
      const nextPairs = await onReload();
      const nextProjects = await loadProjects();
      const changes = diffSync(before, {
        pairs: nextPairs,
        // Реестр не прочитался — старый список оставляем: иначе сообщили бы
        // о пропавших проектах, которых никто не трогал.
        projects: nextProjects ?? before.projects,
      });
      showSyncNote(
        changes.length === 0
          ? "Расхождений не найдено"
          : changes.slice(0, 3).join("; ") +
            (changes.length > 3 ? `; и ещё ${changes.length - 3}` : ""),
      );
    } catch (e) {
      showSyncNote(
        tab === "operations"
          ? `Не удалось обновить операции: ${failureReason(e)}`
          : `Не удалось перечитать состояние: ${failureReason(e)}`,
      );
    } finally {
      syncingRef.current = false;
      setSyncing(false);
    }
  }, [tab, pairs, projects, onReload, loadProjects, showSyncNote]);

  // Возврат к вкладке — тихая перечитка: пользователь ничего не просил,
  // значит и сообщать не о чем. Двойной сигнал (focus + visibilitychange)
  // гасим по времени: за секунду — одна перечитка.
  const lastSilentRef = useRef(0);
  const refreshSilently = useCallback(() => {
    const now = Date.now();
    if (now - lastSilentRef.current < 1000) return;
    lastSilentRef.current = now;
    void onReload();
    void loadProjects();
  }, [onReload, loadProjects]);

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") refreshSilently();
    };
    window.addEventListener("focus", refreshSilently);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.removeEventListener("focus", refreshSilently);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [refreshSilently]);

  const pickProjectFilter = (v: string) => {
    setProjFilter(v);
    try {
      window.localStorage.setItem(PROJ_KEY, v);
    } catch {
      /* ignore */
    }
    onProjectFilterChange?.(v);
  };

  // Открыть проект: вкладка задач, отфильтрованная по нему (drill-down).
  // Когда адресом управляет App, он же и делает переход (/projects/<id>).
  const openProject = (id: string) => {
    if (onProjectOpen) {
      onProjectOpen(id);
      return;
    }
    pickProjectFilter(id);
    pickTab("tasks");
  };

  const projectName = (pid: string | null): string | null => {
    if (pid == null) return null;
    return (projects ?? []).find((p) => p.id === pid)?.name ?? pid;
  };

  // В селекте видно и адрес, когда он разошёлся с именем: иначе проект
  // camera_12 не найти среди подписей camera_9_2025.
  const projectLabel = (p: Project): string =>
    p.id === p.name ? p.name : `${p.name} (${p.id})`;

  // Битые задачи по проектам: проект с проблемами помечаем (мягко).
  const defectTasks = useMemo(() => projectDefects(pairs), [pairs]);

  const [query, setQuery] = useState("");
  // Сортировка и проект — не основные действия: на телефоне они живут
  // под раскрывашкой, чтобы шапка не съедала пол-экрана до первой задачи.
  const [filtersOpen, setFiltersOpen] = useState(false);
  // Свёрнутая кнопка «Фильтры» обязана показывать, что фильтр активен:
  // иначе пустой список выглядит поломкой, а причина спрятана.
  const activeFilterCount =
    (sortMode === "updated" ? 0 : 1) + (projFilter === PROJ_ALL ? 0 : 1);
  const filtersActive = activeFilterCount > 0;
  const resetFilters = () => {
    setSortMode("updated");
    try {
      window.localStorage.setItem(SORT_KEY, "updated");
    } catch {
      /* ignore */
    }
    pickProjectFilter(PROJ_ALL);
  };
  // На телефоне постоянные ✎/🗑 отнимают четверть ширины строки. Там они
  // живут в одном меню «⋯»; на десктопе остаются отдельными кнопками.
  const [rowMenu, setRowMenu] = useState<string | null>(null);

  // Фильтр по несуществующему проекту не должен давать пустой экран:
  // показываем все задачи и говорим, что именно не нашли. Адрес при этом
  // не подменяем — пользователь видит, куда шёл.
  const projectMissing =
    projFilter !== PROJ_ALL &&
    projFilter !== PROJ_NONE &&
    projects !== null &&
    !projects.some((p) => p.id === projFilter);
  const effectiveProjFilter = projectMissing ? PROJ_ALL : projFilter;
  const routeNotice =
    notice ??
    (projectMissing
      ? `Проект «${projFilter}» не найден — показаны все задачи.`
      : null);

  const listed =
    visible === null
      ? null
      : visible.filter((p) => {
          const byProject =
            effectiveProjFilter === PROJ_ALL
              ? true
              : effectiveProjFilter === PROJ_NONE
                ? p.project_id == null
                : p.project_id === effectiveProjFilter;
          if (!byProject) return false;
          const q = query.trim().toLowerCase();
          if (!q) return true;
          return p.id.toLowerCase().includes(q) ||
            (p.name || "").toLowerCase().includes(q);
        });

  // Пока есть индексирующиеся задачи или бегущий экспорт — опрашиваем
  // лёгкий статус (фон сервера). Разметка/мётры не перечитываются:
  // мерж в нарисованные строки, полный список — при смене состава.
  // Опрос прекращается, когда всё тихо.
  useEffect(() => {
    if (
      !pairs ||
      !pairs.some(
        (p) =>
          p.indexing ||
          p.export?.state === "running" ||
          p.export?.state === "cancelling",
      )
    )
      return;
    const id = window.setInterval(onTick, 2000);
    return () => window.clearInterval(id);
  }, [pairs, onTick]);

  const pickFile = (which: "source" | "preview") => (f: File | null) => {
    if (which === "source") setSource(f);
    else setPreview(f);
    if (f && !nameTouched) setName(fileStem(f.name));
  };

  const reset = () => {
    setShowForm(false);
    setName("");
    setNameTouched(false);
    setSource(null);
    setPreview(null);
    setFormError("");
  };

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const first = source ?? preview;
    if (!first) {
      setFormError("Выберите хотя бы один видеофайл");
      return;
    }
    // Форма только стартует заливку и закрывается: прогресс живёт
    // строкой списка (менеджер в App переживает смену экранов),
    // отмена — ведром на строке.
    onStartUpload(name.trim() || fileStem(first.name), {
      source: source ?? undefined,
      preview: preview ?? undefined,
    });
    reset();
  };

  // Синхронизация заливок с серверными записями. Job живёт до
  // готовности записи (без автооткрытия — угон экрана запрещён):
  // готова без rename — снять job (встаёт серверная строка);
  // broken — снять job (ошибку показывает серверная broken-строка);
  // pendingRename — PATCH по готовой записи (rename только вне
  // валидации/индекса, иначе гонка путей). PATCH идёт один за раз.
  const renamingRef = useRef(new Set<string>());
  useEffect(() => {
    if (!pairs) return;
    uploads.forEach((u) => {
      if (!u.serverId || renamingRef.current.has(u.key)) return;
      const entry = pairs.find((p) => p.id === u.serverId);
      if (!entry) return;
      if (entry.broken) {
        onRemoveJob(u.key);
        return;
      }
      if (!entry.indexing) {
        if (u.pendingRename) {
          renamingRef.current.add(u.key);
          renameWorkspace(entry.id, u.pendingRename)
            .then((updated) => {
              renamingRef.current.delete(u.key);
              onUpdateJob(u.key, {
                serverId: updated.id,
                pendingRename: null,
                name: updated.id,
              });
              onChanged();
            })
            .catch((e: Error) => {
              renamingRef.current.delete(u.key);
              onUpdateJob(u.key, { pendingRename: null, error: e.message });
            });
        } else {
          onRemoveJob(u.key);
        }
      }
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pairs, uploads]);

  const renameUpload = (u: UploadJob) => {
    const v = window.prompt("Новое имя задачи", u.name);
    if (v === null) return;
    const t = v.trim();
    if (!t || t === u.name) return;
    onRenameUpload(u.key, t);
  };

  // Серверный дубликат подавляется, пока жив job (иначе две строки
  // об одном: клиентская морфирует фазами, серверная встанет после).
  const shownPairs = (listed ?? []).filter(
    (p) => !uploads.some((u) => u.serverId !== null && u.serverId === p.id),
  );

  const remove = async (p: VideoPair) => {
    const ok = window.confirm(
      `Безвозвратно удалить «${p.id}»?\n` +
        "Будут стёрты видео, фрагменты и результаты экспорта.",
    );
    if (!ok) return;
    try {
      await deleteWorkspace(p.id);
      // Сбрасываем кэш (nonce в frameUrl), чтобы пересозданная под тем же
      // именем задача не подсовывала старые кадры из HTTP-кэша браузера.
      bumpWorkspaceNonce(p.id);
      onChanged();
    } catch (err) {
      window.alert(`Не удалось удалить: ${(err as Error).message}`);
    }
  };

  // ─── Управление проектами (панель в шапке списка) ────────────────────────

  const projOp = async <T,>(op: () => Promise<T>): Promise<T | null> => {
    try {
      const result = await op();
      setProjError("");
      loadProjects();
      return result;
    } catch (e) {
      setProjError((e as Error).message);
      return null;
    }
  };

  const addProject = async () => {
    const pname = newProjectName.trim();
    if (!pname) return;
    if (await projOp(() => createProject(pname))) setNewProjectName("");
  };

  const editProjectName = async (p: Project) => {
    const v = window.prompt(
      "Новое имя проекта (адрес изменится вместе с ним)", p.name);
    if (v === null) return;
    const t = v.trim();
    // Имя и адрес — одна сущность для пользователя: переименование меняет
    // и папку проекта, и project_id в task.json. Повторный OK на старом
    // проекте (имя уже новое, адрес старый) чинит расхождение.
    if (!t || (t === p.name && p.id === t)) return;
    const renamed = await projOp(() => renameProject(p.id, t, t));
    if (!renamed) return;
    if (projFilter === p.id) pickProjectFilter(renamed.id);
    try {
      if (window.localStorage.getItem(PROJ_KEY) === p.id) {
        window.localStorage.setItem(PROJ_KEY, renamed.id);
      }
    } catch {
      /* ignore */
    }
  };

  const removeProject = async (p: Project, mode: "keep" | "cascade") => {
    const ok =
      mode === "keep"
        ? window.confirm(
            `Удалить проект «${p.name}»?\n` +
              `Его задачи (${p.task_count}) останутся без проекта.`,
          )
        : window.confirm(
            `⚠ Удалить проект «${p.name}» ВМЕСТЕ с ` +
              `${p.task_count} задачами?\n` +
              "Будут стёрты видео, фрагменты и результаты экспорта.",
          );
    if (!ok) return;
    if (await projOp(() => deleteProject(p.id, mode))) {
      if (projFilter === p.id) pickProjectFilter(PROJ_ALL);
      onChanged();
    }
  };

  // Перевеска из формы задачи: оптимистично двигаем селект, при сбое
  // откатываем и показываем ошибку формы.
  const changeProject = async (
    p: VideoPair,
    prev: string,
    next: string,
  ) => {
    if (prev === next) return;
    try {
      if (next) await attachTask(next, p.id);
      else if (prev) await detachTask(prev, p.id);
      setEditError("");
      loadProjects();
      onChanged();
    } catch (e) {
      setEditProject(prev);
      setEditError((e as Error).message);
    }
  };

  // ─── Редактирование задачи (inline в списке) ─────────────────────────────

  const openEdit = (p: VideoPair) => {
    // Повторное нажатие карандаша закрывает панель (тумблер).
    if (editingId === p.id) {
      setEditingId(null);
      return;
    }
    setEditingId(p.id);
    setEditName(p.name || p.id);
    setEditProject(p.project_id ?? "");
    setEditBusy(false);
    setEditProgress(null);
    setEditError("");
  };

  const withEditOp = async <T,>(op: () => Promise<T>): Promise<T | null> => {
    setEditBusy(true);
    setEditError("");
    setEditProgress(null);
    try {
      return await op();
    } catch (e) {
      setEditError((e as Error).message);
      return null;
    } finally {
      setEditBusy(false);
    }
  };

  // Отображаемое имя (как task.name в CVAT): дубли разрешены, папка не
  // двигается — гонки путей нет, блокировки на индексацию не нужно.
  const doRename = async (p: VideoPair) => {
    const trimmed = editName.trim();
    if (!trimmed) {
      setEditError("Имя не может быть пустым");
      return;
    }
    if (trimmed === (p.name || p.id)) return;
    await withEditOp(async () => {
      await setTaskName(p.id, trimmed);
      onChanged();
      setEditName(trimmed);
    });
  };

  const doSwap = async (id: string) => {
    await withEditOp(() => swapVideos(id));
    onChanged();
  };

  const doRemoveRole = async (id: string, role: "source" | "preview") => {
    await withEditOp(() => removeWorkspaceVideo(id, role));
    onChanged();
  };

  const doUploadRole = (id: string, role: "source" | "preview", file: File) => {
    setEditBusy(true);
    setEditError("");
    setEditProgress(0);
    setWorkspaceVideo(id, role, file, undefined, setEditProgress)
      .then(() => {
        onChanged();
        setEditProgress(null);
      })
      .catch((e: Error) => {
        setEditError(e.message);
        setEditProgress(null);
      })
      .finally(() => setEditBusy(false));
  };

  const doAssign = async (id: string, role: "source" | "preview", filename: string) => {
    await withEditOp(() => assignWorkspaceVideo(id, role, filename));
    onChanged();
  };

  // ─── Форма редактирования одной задачи ───────────────────────────────────

  const renderEdit = (p: VideoPair) => {
    const current = p.name || p.id;
    return (
    <div className="pair-edit">
      <div className="pair-edit-row">
        <span className="pair-edit-label">Имя</span>
        <input
          type="text"
          name="taskName"
          autoComplete="off"
          aria-label="Имя задачи"
          value={editName}
          onChange={(e) => setEditName(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") doRename(p); }}
        />
        <button
          className="pair-edit-btn-text"
          onClick={() => doRename(p)}
          disabled={editBusy || editName.trim() === current}
          title="Отображаемое имя (дубли разрешены, папка не двигается)"
        >
          Переименовать
        </button>
      </div>

      <div className="pair-edit-row">
        <span className="pair-edit-label">Проект</span>
        <select
          className="pair-edit-select"
          aria-label="Проект задачи"
          value={editProject}
          disabled={editBusy}
          onChange={(e) => {
            const prev = editProject;
            const next = e.target.value;
            setEditProject(next);
            void changeProject(p, prev, next);
          }}
        >
          <option value="">— без проекта —</option>
          {(projects ?? []).map((pr) => (
            <option key={pr.id} value={pr.id}>
              {pr.name}
            </option>
          ))}
        </select>
      </div>

      <RoleField
        role="source"
        name={p.source_name}
        shared={p.source_name === p.preview_name}
        broken={isRoleBroken(p.error_role, "source")}
        hint={defectHint(p.error_role)}
        error={p.error}
        actions={
          p.source_name ? (
            <>
              <FileButton
                className={
                  isRoleBroken(p.error_role, "source")
                    ? "role-action role-action-bad"
                    : "role-action"
                }
                accept={VIDEO_ACCEPT}
                disabled={editBusy}
                title="Заменить видеофайл источника"
                onFile={(f) => doUploadRole(p.id, "source", f)}
              >
                Заменить…
              </FileButton>
              {p.source_name !== p.preview_name && (
                <button
                  className="role-action"
                  onClick={() => doRemoveRole(p.id, "source")}
                  disabled={editBusy}
                >
                  Убрать
                </button>
              )}
            </>
          ) : null
        }
      />

      <RoleField
        role="preview"
        name={p.preview_name}
        shared={p.preview_name === p.source_name}
        broken={isRoleBroken(p.error_role, "preview")}
        hint={defectHint(p.error_role)}
        error={p.error}
        actions={
          p.preview_name ? (
            <>
              <FileButton
                className={
                  isRoleBroken(p.error_role, "preview")
                    ? "role-action role-action-bad"
                    : "role-action"
                }
                accept={VIDEO_ACCEPT}
                disabled={editBusy}
                title="Заменить видеофайл превью"
                onFile={(f) => doUploadRole(p.id, "preview", f)}
              >
                Заменить…
              </FileButton>
              {p.preview_name !== p.source_name && (
                <button
                  className="role-action"
                  onClick={() => doRemoveRole(p.id, "preview")}
                  disabled={editBusy}
                >
                  Убрать
                </button>
              )}
            </>
          ) : null
        }
      />

      {p.unassigned_name && (
        <div className="role-field unassigned">
          <b>Без роли</b>
          <span className="role-name">{p.unassigned_name}</span>
          <button
            className="role-action"
            onClick={() => doAssign(p.id, "source", p.unassigned_name!)}
            disabled={editBusy}
          >
            → источник
          </button>
          <button
            className="role-action"
            onClick={() => doAssign(p.id, "preview", p.unassigned_name!)}
            disabled={editBusy}
          >
            → превью
          </button>
        </div>
      )}

      {p.source_name !== p.preview_name && (
        <div className="pair-edit-row" style={{ marginTop: 4 }}>
          <button
            className="role-action"
            onClick={() => doSwap(p.id)}
            disabled={editBusy}
          >
            ⇅ Поменять местами
          </button>
        </div>
      )}

      {editProgress !== null && (
        <div className="pair-edit-progress">
          <div className="pair-edit-progress-bar" style={{ width: `${Math.round(editProgress * 100)}%` }} />
        </div>
      )}
      {editProgress !== null && editBusy && editProgress >= 1 && (
        <div className="pair-edit-verifying">Проверка видео…</div>
      )}
      {editError && (
        <div className="pair-edit-error" role="alert">
          {editError}
        </div>
      )}

      <div className="pair-edit-row">
        <span className="pair-edit-label">Бэкап</span>
        <Hint
          className="role-action"
          text="Экспорт бэкапа — скачать задачу целиком (видео + разметка + паспорт)"
          pin={false}
          focusable={false}
        >
          <JobAction
            buttonClassName="role-action-plain"
            label="⤓ Бэкап"
            shortLabel="Бэкап"
            disabled={editBusy}
            request={() => ({
              type: "backup.task",
              target: { kind: "task", id: p.id },
            })}
            downloadName={`${p.id}-backup.zip`}
            onError={setEditError}
          />
        </Hint>
        <Hint
          className="role-action"
          text="Экспорт разметки — скачать fragments.tsv + манифест (без видео)"
          pin={false}
          focusable={false}
        >
          <JobAction
            buttonClassName="role-action-plain"
            label="⤓ Разметка"
            shortLabel="Разметка"
            disabled={editBusy}
            request={() => ({
              type: "annotations.export",
              target: { kind: "task", id: p.id },
            })}
            downloadName={`${p.id}-annotations.zip`}
            onError={setEditError}
          />
        </Hint>
        <Hint
          className="role-action"
          text="Импорт разметки — применить архив разметки к задаче (видео не трогается)"
          pin={false}
          focusable={false}
        >
          <JobFileAction
            buttonClassName="role-action-plain"
            label="⤒ Импорт"
            shortLabel="Импорт"
            title="Импорт разметки из архива"
            disabled={editBusy}
            request={(uploadId) => ({
              type: "annotations.import",
              target: { kind: "task", id: p.id },
              params: { upload_id: uploadId },
            })}
            onDone={() => onChanged()}
            onError={setEditError}
          />
        </Hint>
      </div>

      <div className="pair-edit-row pair-edit-row-right">
        <button
          className="pair-edit-btn-text"
          onClick={() => { setEditingId(null); onChanged(); }}
        >
          Готово
        </button>
      </div>
    </div>
    );
  };

  // ─── Render ──────────────────────────────────────────────────────────────

  // ─── Render ──────────────────────────────────────────────────────────────

  return (
    <div className="pair-list">
      <h1 className="sr-only">
        VideoCutter —{" "}
        {tab === "tasks"
          ? "задачи"
          : tab === "projects"
            ? "проекты"
            : "фоновые операции"}
      </h1>
      <div className="pair-list-head">
        <div className="title-row">
          <div
            className="tabs"
            role="tablist"
            aria-label="Разделы"
            onKeyDown={onTabsKeyDown}
          >
            <button
              ref={projectsTabRef}
              id="tab-projects"
              role="tab"
              aria-selected={tab === "projects"}
              aria-controls="projects-panel"
              tabIndex={tab === "projects" ? 0 : -1}
              className={tab === "projects" ? "tab active" : "tab"}
              onClick={() => pickTab("projects")}
            >
              Проекты{" "}
              <span className="tab-count">{projects !== null ? projects.length : "…"}</span>
            </button>
            <button
              ref={tasksTabRef}
              id="tab-tasks"
              role="tab"
              aria-selected={tab === "tasks"}
              aria-controls="tasks-panel"
              tabIndex={tab === "tasks" ? 0 : -1}
              className={tab === "tasks" ? "tab active" : "tab"}
              onClick={() => pickTab("tasks")}
            >
              Задачи{" "}
              <span className="tab-count">
                {listed !== null ? listed.length : "…"}
              </span>
            </button>
            <button
              ref={operationsTabRef}
              id="tab-operations"
              role="tab"
              aria-selected={tab === "operations"}
              aria-controls="operations-panel"
              tabIndex={tab === "operations" ? 0 : -1}
              className={tab === "operations" ? "tab active" : "tab"}
              onClick={() => pickTab("operations")}
            >
              Фоновые операции{" "}
              <span className="tab-count">
                {activeJobs !== null ? activeJobs : "…"}
              </span>
            </button>
          </div>
          <button
            className={syncing ? "sync-btn syncing" : "sync-btn"}
            onClick={() => {
              void syncNow();
            }}
            disabled={syncing}
            aria-busy={syncing}
            title={
              tab === "operations"
                ? "Обновить список операций"
                : "Перечитать состояние с диска: задачи, проекты, нарезки"
            }
            aria-label={
              tab === "operations"
                ? "Обновить список операций"
                : "Синхронизировать с диском"
            }
          >
            <span aria-hidden="true">⟳</span>
          </button>
          <div className="title-actions">
            {tab === "tasks" && (
              <button
                className="btn primary"
                onClick={() => (showForm ? reset() : setShowForm(true))}
              >
                {showForm ? "Отмена" : "＋ Добавить видео"}
              </button>
            )}
            {onLogout && (
              <button
                className="btn"
                onClick={onLogout}
                title="Забыть токен и выйти"
              >
                Выйти
              </button>
            )}
          </div>
        </div>
        {routeNotice && (
          <div className="route-notice" role="status">
            {routeNotice}
          </div>
        )}
        {tab === "tasks" && (
          <div className="toolbar-row">
            <input
              className="search"
              type="search"
              value={query}
              placeholder="Поиск задач…"
              aria-label="Поиск по имени задачи"
              onChange={(e) => setQuery(e.target.value)}
            />
            <button
              type="button"
              className="btn filters-toggle"
              aria-expanded={filtersOpen}
              aria-controls="pair-filters"
              aria-label={
                filtersActive
                  ? `Фильтры, активны: ${activeFilterCount}`
                  : "Фильтры"
              }
              onClick={() => setFiltersOpen((v) => !v)}
            >
              Фильтры
              {filtersActive && (
                <span className="filters-badge" aria-hidden="true">
                  {activeFilterCount}
                </span>
              )}
            </button>
            <div
              id="pair-filters"
              className={filtersOpen ? "filters-fields open" : "filters-fields"}
            >
              <label className="field">
                Сортировка{" "}
                <select
                  value={sortMode}
                  onChange={(e) => {
                    const v = e.target.value as SortMode;
                    setSortMode(v);
                    try {
                      window.localStorage.setItem(SORT_KEY, v);
                    } catch {
                      /* ignore */
                    }
                  }}
                >
                  <option value="updated">Недавние</option>
                  <option value="created">Новые</option>
                  <option value="opened">Открытые</option>
                  <option value="name">По имени</option>
                </select>
              </label>
              <label className="field">
                Проект{" "}
                <select
                  value={projFilter}
                  onChange={(e) => pickProjectFilter(e.target.value)}
                >
                  <option value={PROJ_ALL}>Все проекты</option>
                  <option value={PROJ_NONE}>Без проекта</option>
                  {(projects ?? []).map((p) => (
                    <option key={p.id} value={p.id}>
                      {projectLabel(p)}
                    </option>
                  ))}
                </select>
              </label>
              {filtersActive && (
                <button
                  type="button"
                  className="btn filters-reset"
                  onClick={resetFilters}
                >
                  Сбросить фильтры
                </button>
              )}
            </div>
          </div>
        )}
      </div>

      {tab === "projects" && (
        <div
          id="projects-panel"
          className="tab-panel"
          role="tabpanel"
          aria-labelledby="tab-projects"
        >
        <div className="project-panel">
          <div className="project-create">
            <input
              type="text"
              name="projectName"
              autoComplete="off"
              aria-label="Название нового проекта"
              value={newProjectName}
              placeholder="Название нового проекта"
              onChange={(e) => setNewProjectName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void addProject();
              }}
            />
            <button
              className="btn"
              onClick={() => void addProject()}
              disabled={!newProjectName.trim()}
            >
              Создать проект
            </button>
            <JobFileAction
              buttonClassName="btn"
              label="Восстановить из бэкапа…"
              shortLabel="восстановление"
              title="Восстановить задачу/проект из zip-бэкапа (совпадающие имена получат суффикс _1)"
              request={(uploadId) => ({
                type: "backup.import",
                target: { kind: "upload", id: uploadId },
                params: { on_conflict: "rename" },
              })}
              onDone={() => {
                void loadProjects();
                onChanged();
              }}
              onError={setProjError}
            />
          </div>
          {projError && (
            <div className="pair-edit-error" role="alert">
              {projError}
            </div>
          )}
          <ul className="project-rows">
            {(projects ?? []).map((p) => {
              const bad = defectTasks.get(p.id) ?? [];
              return (
              <li key={p.id} className={bad.length ? "project-bad" : undefined}>
                <button
                  className="project-open"
                  title="Показать задачи проекта"
                  onClick={() => openProject(p.id)}
                >
                  <span className="project-name">
                    {bad.length > 0 && (
                      <Hint
                        className="project-defect"
                        text={`Проблемные задачи: ${bad.join(", ")}`}
                      >
                        ⚠
                      </Hint>
                    )}
                    {p.name}
                    {p.id !== p.name && (
                      <span
                        className="project-id"
                        title="Адрес проекта (project_id в task.json)"
                      >
                        {p.id}
                      </span>
                    )}
                  </span>
                  <span className="project-meta">
                    {projectMeta(p)} →
                  </span>
                </button>
                <div className="pair-actions">
                  <JobAction
                    buttonClassName="pair-edit-btn"
                    label="⤓"
                    shortLabel="Бэкап проекта"
                    ariaLabel="Скачать бэкап проекта"
                    title="Скачать бэкап проекта"
                    compact
                    request={() => ({
                      type: "backup.project",
                      target: { kind: "project", id: p.id },
                    })}
                    downloadName={`${p.id}-backup.zip`}
                    onError={setProjError}
                  />
                  <button
                    className="pair-edit-btn"
                    title="Переименовать проект (имя и адрес)"
                    aria-label="Переименовать проект (имя и адрес)"
                    onClick={() => void editProjectName(p)}
                  >
                    <span aria-hidden="true">✎</span>
                  </button>
                  <button
                    className="pair-edit-btn"
                    title="Удалить проект (задачи останутся без проекта)"
                    aria-label="Удалить проект (задачи останутся без проекта)"
                    onClick={() => void removeProject(p, "keep")}
                  >
                    <span aria-hidden="true">✕</span>
                  </button>
                  <button
                    className="pair-delete"
                    title="Удалить проект ВМЕСТЕ с задачами и видео"
                    aria-label="Удалить проект вместе с задачами и видео"
                    onClick={() => void removeProject(p, "cascade")}
                  >
                    <span aria-hidden="true">🗑</span>
                  </button>
                </div>
              </li>
              );
            })}
            {projects !== null && projects.length === 0 && (
              <li className="empty">Проектов пока нет.</li>
            )}
          </ul>
          <div className="project-hint">
            Задачи перевешиваются в их форме редактирования (✎ → «Проект»).
          </div>
        </div>
        </div>
      )}

      {tab === "operations" && (
        <div
          id="operations-panel"
          className="tab-panel"
          role="tabpanel"
          aria-labelledby="tab-operations"
        >
          <OperationsPanel
            ref={operationsRef}
            onOpenTask={onSelect}
            onOpenProject={onProjectOpen}
          />
        </div>
      )}

      {tab === "tasks" && (
        <div
          id="tasks-panel"
          className="tab-panel"
          role="tabpanel"
          aria-labelledby="tab-tasks"
        >
          {showForm && (
            <form className="upload" onSubmit={submit}>
              <h3>Новое видео</h3>
          <label className="upload-role">
            <span>Источник (из него вырезаются фрагменты)</span>
            <input
              type="file"
              accept={VIDEO_ACCEPT}
              onChange={(e) => pickFile("source")(e.target.files?.[0] ?? null)}
            />
          </label>
          <label className="upload-role">
            <span>Превью (что показывается)</span>
            <input
              type="file"
              accept={VIDEO_ACCEPT}
              onChange={(e) => pickFile("preview")(e.target.files?.[0] ?? null)}
            />
          </label>
          <label>
            Имя workspace
            <input
              type="text"
              value={name}
              placeholder="например, vyezd"
              onChange={(e) => {
                setName(e.target.value);
                setNameTouched(true);
              }}
            />
          </label>
          <div className="name-preview">
            Задача будет называться: «
            {name.trim() || (firstFile ? fileStem(firstFile.name) : "—")}»
          </div>
          {formError && (
            <div className="upload-error" role="alert">
              {formError}
            </div>
          )}
          <button type="submit" disabled={!source && !preview}>
            Загрузить
          </button>
        </form>
      )}

      <ul>
        {pairs === null && <li className="loading">Загрузка списка…</li>}
        {uploads.map((u) => {
          const entry =
            u.serverId && pairs
              ? pairs.find((p) => p.id === u.serverId) ?? null
              : null;
          const meta = u.error
            ? `⚠ ${u.error}`
            : entry && entry.indexing
              ? entry.indexing_progress != null
                ? `Индексируется… ${formatPercent(Math.round(entry.indexing_progress * 100))}`
                : "Индексируется…"
              : uploadLabel(u);
          // Канва — слои фаз: фон = цвет завершённой предыдущей фазы
          // (или тёмный), заливка = цвет текущей. Преемственность видна
          // буквально: каждый этап ложится поверх предыдущего.
          // upload #0077ff → receipt #00bebe → indexing #8b5cf6.
          const layers =
            entry && entry.indexing
              ? {
                base: "#00bebe",
                fill: "#8b5cf6",
                frac: entry.indexing_progress ?? 0,
              }
              : u.progress < 1
                ? { base: "#14141f", fill: "#0077ff", frac: u.progress }
                : {
                  base: "#0077ff",
                  fill: "#00bebe",
                  frac: u.serverTotal
                    ? Math.min(
                      1,
                      (u.serverReceived ?? 0) / Math.max(1, u.serverTotal),
                    )
                    : 0,
                };
          return (
            <PairRowFrame
              key={u.key}
              label={u.name}
              meta={meta}
              background={
                <StatusbarPreview
                  className="pair-bg"
                  progress={layers}
                  title="Прогресс создания задачи"
                />
              }
              actions={
                u.error ? (
                  <button
                    className="pair-edit-btn"
                    title="Убрать из списка"
                    aria-label="Убрать из списка"
                    onClick={() => onDismissUpload(u.key)}
                  >
                    <span aria-hidden="true">✕</span>
                  </button>
                ) : (
                  <>
                    <button
                      className="pair-edit-btn"
                      title="Переименовать задачу"
                      aria-label="Переименовать задачу"
                      onClick={() => renameUpload(u)}
                    >
                      <span aria-hidden="true">✎</span>
                    </button>
                    <button
                      className="pair-delete"
                      title="Отменить создание задачи"
                      aria-label="Отменить создание задачи"
                      onClick={() => onCancelUpload(u.key)}
                    >
                      <span aria-hidden="true">🗑</span>
                    </button>
                  </>
                )
              }
            />
          );
        })}
        {listed !== null &&
          listed.length === 0 &&
          uploads.length === 0 && (
            <li className="empty">
              {query.trim() ? (
                <>
                  <span>По запросу «{query.trim()}» ничего не найдено.</span>
                  <button
                    type="button"
                    className="btn empty-reset"
                    onClick={() => setQuery("")}
                  >
                    Сбросить поиск
                  </button>
                </>
              ) : visible !== null && visible.length > 0 ? (
                "В выбранном проекте нет задач."
              ) : (
                "Пока нет задач."
              )}
            </li>
          )}
        {shownPairs.map((p) =>
          p.broken ? (
            <PairRowFrame
              key={p.id}
              className="broken"
              label={
                <>
                  <Hint
                    className="pair-bad-mark"
                    text={p.error || "Не удалось прочитать задачу"}
                  >
                    ⚠
                  </Hint>
                  {p.name || p.id}
                </>
              }
              meta={
                <>
                  {isRoleBroken(p.error_role, "source") ? (
                    <Hint
                      className="pair-role-bad"
                      text={p.error || "Файл не читается"}
                    >
                      {p.source_name}
                    </Hint>
                  ) : (
                    <span>{p.source_name}</span>
                  )}
                  {p.preview_name && p.preview_name !== p.source_name ? (
                    <>
                      {" → "}
                      {isRoleBroken(p.error_role, "preview") ? (
                        <Hint
                          className="pair-role-bad"
                          text={p.error || "Файл не читается"}
                        >
                          {p.preview_name}
                        </Hint>
                      ) : (
                        <span>{p.preview_name}</span>
                      )}
                    </>
                  ) : null}
                  {projectName(p.project_id) !== null &&
                    ` · ⧉ ${projectName(p.project_id)}`}
                </>
              }
              actions={
                <>
                  <button
                    className="pair-edit-btn"
                    title="Изменить"
                    aria-label="Изменить"
                    onClick={() => openEdit(p)}
                  >
                    <span aria-hidden="true">✎</span>
                  </button>
                  <button
                    className="pair-delete"
                    title="Удалить workspace"
                    aria-label="Удалить workspace"
                    onClick={() => remove(p)}
                  >
                    <span aria-hidden="true">🗑</span>
                  </button>
                </>
              }
            >
              {editingId === p.id && renderEdit(p)}
            </PairRowFrame>
          ) : (
          <li key={p.id} className={editingId === p.id ? "editing" : undefined}>
            <div className="pair-row">
              <button
                className="pair-open"
                data-pair-id={p.id}
                onClick={() => onSelect(p.id)}
                disabled={p.indexing}
                title={p.indexing ? "Индексируется — подождите готовности" : `Открыть ${p.id}`}
              >
                <StatusbarPreview
                  className="pair-bg"
                  totalFrames={p.total_frames}
                  fragments={p.fragments}
                  position={p.position}
                  scheme={p.indexing ? "indexing" : undefined}
                  progress={p.indexing ? {
                    base: "#14141f",
                    fill: "#8b5cf6",
                    frac: p.indexing_progress ?? 0,
                  } : undefined}
                />
                <span className="pair-label">{p.name || p.id}</span>
                <span className="pair-meta">
                  {p.source_name}
                  {p.preview_name && p.preview_name !== p.source_name
                    ? ` → ${p.preview_name}`
                    : ""}
                  {projectName(p.project_id) !== null &&
                    ` · ⧉ ${projectName(p.project_id)}`}
                  {p.indexing
                    ? (p.indexing_progress != null
                      ? ` · Индексируется… ${formatPercent(Math.round(p.indexing_progress * 100))}`
                      : " · ⏳ Индексируется…")
                    : ` · ${taskStatsMeta(p)} · ${p.width}×${p.height}`}
                  {p.name && p.name !== p.id ? ` · [${p.id}]` : ""}
                </span>
                {p.pair_warning && (
                  <span className="pair-warn" title={p.pair_warning}>
                    ⚠ {p.pair_warning}
                  </span>
                )}
                {p.export?.state === "running" && (
                  <span className="pair-warn" title="Экспорт выполняется">
                    ⏳ экспорт {p.export.index}/{p.export.total}
                  </span>
                )}
                {p.export?.state === "cancelling" && (
                  <span className="pair-warn">⏳ отмена экспорта…</span>
                )}
                {p.export?.state === "done" && (
                  <span
                    className="pair-warn"
                    title="Нарезки готовы — откройте задачу"
                  >
                    ✓ нарезки готовы
                  </span>
                )}
                {p.export?.state === "error" && (
                  <span
                    className="pair-warn"
                    title={p.export.error || "Ошибка экспорта"}
                  >
                    ⚠ ошибка экспорта
                  </span>
                )}
              </button>
              <div className="pair-actions row-actions">
                <button
                  className="pair-edit-btn"
                  title="Изменить"
                  aria-label="Изменить"
                  onClick={() => openEdit(p)}
                >
                  <span aria-hidden="true">✎</span>
                </button>
                <button
                  className="pair-delete"
                  title="Удалить workspace"
                  aria-label="Удалить workspace"
                  onClick={() => remove(p)}
                >
                  <span aria-hidden="true">🗑</span>
                </button>
                <Popover
                  label={`Действия: ${p.name || p.id}`}
                  trigger={<span aria-hidden="true">⋯</span>}
                  triggerLabel={`Действия: ${p.name || p.id}`}
                  triggerTitle="Действия"
                  triggerClassName="pair-edit-btn"
                  open={rowMenu === p.id}
                  onOpenChange={(v) => setRowMenu(v ? p.id : null)}
                >
                  <div className="menu-stack">
                    <button
                      type="button"
                      className="menu-action"
                      onClick={() => {
                        setRowMenu(null);
                        openEdit(p);
                      }}
                    >
                      <span className="menu-action-title">
                        <span aria-hidden="true">✎</span> Изменить
                      </span>
                    </button>
                    <button
                      type="button"
                      className="menu-action pair-menu-danger"
                      onClick={() => {
                        setRowMenu(null);
                        void remove(p);
                      }}
                    >
                      <span className="menu-action-title">
                        <span aria-hidden="true">🗑</span> Удалить
                      </span>
                    </button>
                  </div>
                </Popover>
              </div>
            </div>
            {editingId === p.id && renderEdit(p)}
          </li>
          )
        )}
      </ul>
        {((listed?.length ?? 0) > 0 || uploads.length > 0) && (
          <div
            className="timeline-legend"
            role="note"
            aria-label="Легенда цветов таймлайна"
          >
            <div className="timeline-legend-row">
              <span className="timeline-legend-title">Разметка:</span>
              {TIMELINE_LEGEND.map((item) => (
                <span key={item.label}>
                  <LegendSwatch color={item.color} />
                  {item.label}
                </span>
              ))}
            </div>
            <div className="timeline-legend-row">
              <span className="timeline-legend-title">Создание задачи:</span>
              {PROGRESS_LEGEND.map((item) => (
                <span key={item.label}>
                  <LegendSwatch color={item.color} />
                  {item.label}
                </span>
              ))}
            </div>
          </div>
        )}
        </div>
      )}
      {syncNote && (
        <div className="sync-toast" role="status">
          {syncNote}
        </div>
      )}
    </div>
  );
}
