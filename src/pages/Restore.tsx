import { useState, useMemo, useCallback, useEffect, useRef } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { RotateCcw, Loader2, Search, RefreshCw, CheckCircle, Clock, Database, X, ArrowUp, ArrowDown, ArrowUpDown, FileUp, Trash2, Info, AlertTriangle } from "lucide-react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { PageHeader } from "@/components/ui/PageHeader";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { fetchBackups, restoreBackup, deleteBackup, fetchJobs, importBackups, createDownloadTicket, fetchDownloads, fetchRestores } from "@/api";
import type { BackupRecord, RestoreRequest } from "@/api/types";
import { RestoreDialog } from "@/components/RestoreDialog";
import { RestoreActivity } from "@/components/RestoreActivity";
import { busyBackups, type PendingAction } from "@/lib/restoreActivity";
import {
  RESTORE_BACKUP_PARAM,
  RESTORE_LIST_LIMIT,
  WARNING_NOT_RESTORABLE_REASON,
  backupLinkNotice,
  backupRowId,
  isRestorable,
  parseBackupParam,
} from "@/lib/links";
import { useBackupLink } from "@/hooks/useBackupLink";

function formatSize(bytes: number | null): string {
  if (!bytes) return "—";
  if (bytes >= 1_073_741_824) return `${(bytes / 1_073_741_824).toFixed(1)} GB`;
  if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

function formatDuration(seconds: number | null): string {
  if (!seconds) return "—";
  if (seconds >= 3600) return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
  if (seconds >= 60) return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
  return `${Math.floor(seconds)}s`;
}

function formatDate(dateStr: string | null): string {
  if (!dateStr) return "—";
  return new Date(dateStr).toLocaleString();
}

export default function Restore() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [jobFilter, setJobFilter] = useState("all");
  const [volumeFilter, setVolumeFilter] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [restoreTarget, setRestoreTarget] = useState<BackupRecord | null>(null);
  const [deleteId, setDeleteId] = useState<number | null>(null);
  const [importDialogOpen, setImportDialogOpen] = useState(false);
  const [importJobId, setImportJobId] = useState<string>("");

  // Sorting
  type SortKey = "id" | "job_name" | "status" | "size_bytes" | "duration_seconds" | "volumes" | "started_at";
  const [sortKey, setSortKey] = useState<SortKey>("started_at");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");
  const toggleSort = useCallback((key: SortKey) => {
    if (sortKey === key) {
      setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir(key === "started_at" || key === "id" ? "desc" : "asc");
    }
  }, [sortKey]);

  // Only fetch restorable backups (success + warning)
  const { data: successBackups = [], isLoading: loadingSuccess, error: successError, refetch: refetchSuccess } = useQuery({
    queryKey: ["backups", "success"],
    queryFn: () => fetchBackups({ status: "success", limit: RESTORE_LIST_LIMIT }),
  });
  const { data: warningBackups = [], isLoading: loadingWarning, error: warningError, refetch: refetchWarning } = useQuery({
    queryKey: ["backups", "warning"],
    queryFn: () => fetchBackups({ status: "warning", limit: RESTORE_LIST_LIMIT }),
  });
  const listsError = successError ?? warningError ?? null;
  const isLoading = loadingSuccess || loadingWarning;
  const backups = useMemo(() =>
    [...successBackups, ...warningBackups].sort((a, b) =>
      new Date(b.started_at).getTime() - new Date(a.started_at).getTime()
    ), [successBackups, warningBackups]);

  const refetchLists = useCallback(
    () => Promise.all([refetchSuccess(), refetchWarning()]),
    [refetchSuccess, refetchWarning],
  );
  const refetch = () => { refetchLists(); };

  // A link from elsewhere (e.g. a job's backup history) can name one backup
  // with ?backup=<id>. It is resolved against the list (refetching it, then
  // looking the backup up by id if needed); the row is then scrolled to,
  // highlighted and focused, so the next Tab reaches its Restore button.
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const focusBackupId = parseBackupParam(searchParams.get(RESTORE_BACKUP_PARAM));
  const linkOutcome = useBackupLink({
    targetId: focusBackupId,
    locationKey: location.key,
    backups,
    listsSettled: !isLoading,
    listsError,
    refetchLists,
  });
  const linkNotice = focusBackupId === null ? null : backupLinkNotice(focusBackupId, linkOutcome);
  const addedBackup = linkOutcome.kind === "found" && linkOutcome.added ? linkOutcome.record : null;
  // Rows shown in the table: the loaded lists plus a linked backup that is
  // older than the loaded window. Summary cards keep counting the lists only.
  const listedBackups = useMemo(
    () => (addedBackup ? [...backups, addedBackup] : backups),
    [backups, addedBackup],
  );

  // Get jobs list for the filter dropdown
  const { data: jobs = [] } = useQuery({ queryKey: ["jobs"], queryFn: fetchJobs });

  // Derive unique job names and volume names from the backup data
  const jobNames = useMemo(() => [...new Set(listedBackups.map((b) => b.job_name))].sort(), [listedBackups]);
  const allVolumes = useMemo(() => {
    const set = new Set<string>();
    listedBackups.forEach((b) => b.volumes_backed_up.forEach((v) => set.add(v)));
    return [...set].sort();
  }, [listedBackups]);

  // Restores and downloads confirmed on this page, shown as in progress from
  // the moment they are confirmed until the server reports how they ended.
  const [pendingActions, setPendingActions] = useState<PendingAction[]>([]);
  const pendingSeq = useRef(0);
  const addPending = (action: Omit<PendingAction, "key">): string => {
    const key = `action-${++pendingSeq.current}`;
    setPendingActions((prev) => [...prev, { ...action, key } as PendingAction]);
    return key;
  };
  const updatePending = (key: string, patch: Partial<PendingAction>) =>
    setPendingActions((prev) => prev.map((p) => (p.key === key ? ({ ...p, ...patch } as PendingAction) : p)));
  const resolvePending = useCallback(
    (key: string) => setPendingActions((prev) => prev.filter((p) => p.key !== key)),
    [],
  );

  const restoreMutation = useMutation({
    mutationFn: ({ id, body }: { id: number; body: RestoreRequest }) => restoreBackup(id, body),
    onSuccess: (res) => {
      toast.success(res.message, { description: "Its progress is shown on this page and in the Job Queue." });
      queryClient.invalidateQueries({ queryKey: ["backups"] });
      queryClient.invalidateQueries({ queryKey: ["logs"] });
      queryClient.invalidateQueries({ queryKey: ["restores"] });
    },
    onError: (err: Error) => toast.error(err.message),
  });

  // The same cache entries RestoreActivity polls: used to mark busy rows.
  const { data: downloads = [] } = useQuery({ queryKey: ["downloads"], queryFn: fetchDownloads });
  const { data: restoreTasks = [] } = useQuery({
    queryKey: ["restores"],
    queryFn: () => fetchRestores({ limit: 50 }),
  });
  const busy = useMemo(
    () => busyBackups(pendingActions, restoreTasks, downloads),
    [pendingActions, restoreTasks, downloads],
  );

  const startRestore = async (id: number, body: RestoreRequest) => {
    const key = addPending({ kind: "restore", backupId: id });
    try {
      const res = await restoreMutation.mutateAsync({ id, body });
      updatePending(key, { restoreId: res.restore_id });
    } catch (err) {
      resolvePending(key);
      throw err;
    }
  };

  // A browser download cannot send the auth header, so ask for a one-time
  // link first; the browser then streams the file straight to disk.
  const downloadMutation = useMutation({
    mutationFn: createDownloadTicket,
    onSuccess: (ticket, id) => {
      const a = document.createElement("a");
      a.href = ticket.url;
      a.rel = "noopener";
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast.success(`Downloading backup #${id}`, { description: "Its progress is shown on this page." });
      queryClient.invalidateQueries({ queryKey: ["logs"] });
      queryClient.invalidateQueries({ queryKey: ["downloads"] });
    },
    onError: (err: Error) => toast.error(err.message),
  });

  const startDownload = async (id: number) => {
    const key = addPending({ kind: "download", backupId: id });
    try {
      const ticket = await downloadMutation.mutateAsync(id);
      // Without an id (an older server) the row can only wait for the timeout.
      updatePending(key, { downloadId: ticket.download_id ?? undefined, issuedAt: Date.now() });
    } catch (err) {
      resolvePending(key);
      throw err;
    }
  };

  const deleteMutation = useMutation({
    mutationFn: deleteBackup,
    onSuccess: (res) => {
      if (res?.storage_missing) {
        toast.success("Removed from history; the archive was not deleted (its storage backend no longer exists)");
      } else if (res?.archive_deleted) {
        toast.success("Backup deleted from storage and records");
      } else {
        toast.success("Backup record removed");
      }
      queryClient.invalidateQueries({ queryKey: ["backups"] });
      setDeleteId(null);
    },
    onError: (err: Error) => toast.error(err.message),
  });

  const importMutation = useMutation({
    mutationFn: (jobId: number) => importBackups(jobId),
    onSuccess: (data) => {
      if (data.imported > 0) {
        toast.success(data.message);
      } else {
        toast.info(data.message);
      }
      queryClient.invalidateQueries({ queryKey: ["backups"] });
      setImportDialogOpen(false);
      setImportJobId("");
    },
    onError: (err: Error) => toast.error(err.message),
  });

  const filtered = useMemo(() => listedBackups.filter((b) => {
    // Text search
    if (search) {
      const s = search.toLowerCase();
      if (!b.job_name.toLowerCase().includes(s) && !b.storage_path?.toLowerCase().includes(s)) {
        return false;
      }
    }
    // Job filter
    if (jobFilter !== "all" && b.job_name !== jobFilter) return false;
    // Volume filter
    if (volumeFilter && !b.volumes_backed_up.some((v) => v.toLowerCase().includes(volumeFilter.toLowerCase()))) return false;
    // Date from
    if (dateFrom) {
      const from = new Date(dateFrom);
      if (new Date(b.started_at) < from) return false;
    }
    // Date to
    if (dateTo) {
      const to = new Date(dateTo);
      to.setHours(23, 59, 59, 999);
      if (new Date(b.started_at) > to) return false;
    }
    return true;
  }), [listedBackups, search, jobFilter, volumeFilter, dateFrom, dateTo]);

  const hasActiveFilters = search || jobFilter !== "all" || volumeFilter || dateFrom || dateTo;
  const clearFilters = () => { setSearch(""); setJobFilter("all"); setVolumeFilter(""); setDateFrom(""); setDateTo(""); };

  // Apply sorting to filtered results
  const sorted = useMemo(() => {
    const arr = [...filtered];
    arr.sort((a, b) => {
      let cmp = 0;
      switch (sortKey) {
        case "id": cmp = a.id - b.id; break;
        case "job_name": cmp = a.job_name.localeCompare(b.job_name); break;
        case "status": cmp = a.status.localeCompare(b.status); break;
        case "size_bytes": cmp = (a.size_bytes ?? 0) - (b.size_bytes ?? 0); break;
        case "duration_seconds": cmp = (a.duration_seconds ?? 0) - (b.duration_seconds ?? 0); break;
        case "volumes": cmp = a.volumes_backed_up.join(",").localeCompare(b.volumes_backed_up.join(",")); break;
        case "started_at": cmp = new Date(a.started_at).getTime() - new Date(b.started_at).getTime(); break;
      }
      return sortDir === "asc" ? cmp : -cmp;
    });
    return arr;
  }, [filtered, sortKey, sortDir]);

  // Scroll to and focus the linked row once per navigation (keyed on the
  // location, so following a link to the same backup again refocuses it).
  // If filters hide the row, clear them and try again on the next render.
  const focusedFor = useRef<string | null>(null);
  const linkedRowId = linkOutcome.kind === "found" ? linkOutcome.record.id : null;
  useEffect(() => {
    if (linkedRowId === null || focusedFor.current === location.key) return;
    const row = document.getElementById(backupRowId(linkedRowId));
    if (!row) {
      setSearch(""); setJobFilter("all"); setVolumeFilter(""); setDateFrom(""); setDateTo("");
      return;
    }
    focusedFor.current = location.key;
    row.scrollIntoView?.({ block: "center", behavior: "smooth" });
    row.focus({ preventScroll: true });
    // `sorted` is the rendered row set: re-check once cleared filters reveal the row.
  }, [linkedRowId, location.key, sorted]);

  const SortIcon = ({ col }: { col: SortKey }) => {
    if (sortKey !== col) return <ArrowUpDown className="h-3 w-3 ml-1 opacity-40" />;
    return sortDir === "asc" ? <ArrowUp className="h-3 w-3 ml-1" /> : <ArrowDown className="h-3 w-3 ml-1" />;
  };

  return (
    <div>
      <PageHeader
        title="Restore"
        description="Browse restorable backups and restore volumes from previous backups"
        action={
          <Button variant="outline" className="gap-2 border-border" onClick={() => setImportDialogOpen(true)}>
            <FileUp className="h-4 w-4" /> Import Existing Backups
          </Button>
        }
      />

      <RestoreActivity pending={pendingActions} onResolved={resolvePending} />

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4 mb-6">
        <Card className="glass-panel border-border animate-fade-in min-w-0">
          <CardContent className="pt-6">
            <div className="flex items-center gap-4">
              <div className="h-12 w-12 rounded-lg bg-primary/10 flex items-center justify-center">
                <Database className="h-6 w-6 text-primary" />
              </div>
              <div>
                <p className="text-2xl font-semibold">{backups.length}</p>
                <p className="text-sm text-muted-foreground">Restorable Backups</p>
              </div>
            </div>
          </CardContent>
        </Card>
        <Card className="glass-panel border-border animate-fade-in min-w-0">
          <CardContent className="pt-6">
            <div className="flex items-center gap-4">
              <div className="h-12 w-12 rounded-lg bg-success/10 flex items-center justify-center">
                <CheckCircle className="h-6 w-6 text-success" />
              </div>
              <div>
                <p className="text-2xl font-semibold">{jobNames.length}</p>
                <p className="text-sm text-muted-foreground">Jobs With Backups</p>
              </div>
            </div>
          </CardContent>
        </Card>
        <Card className="glass-panel border-border animate-fade-in min-w-0">
          <CardContent className="pt-6">
            <div className="flex items-center gap-4">
              <div className="h-12 w-12 shrink-0 rounded-lg bg-warning/10 flex items-center justify-center">
                <Clock className="h-6 w-6 text-warning" />
              </div>
              <div className="min-w-0">
                <p className="text-2xl font-semibold">
                  {backups.length > 0 ? formatDate(backups[0]?.started_at) : "—"}
                </p>
                <p className="text-sm text-muted-foreground">Latest Backup</p>
              </div>
            </div>
          </CardContent>
        </Card>
      </div>

      {linkNotice && (
        <div
          role="status"
          data-testid="backup-link-notice"
          className={`mb-4 flex items-start gap-3 rounded-lg border p-4 text-sm ${
            linkNotice.tone === "error"
              ? "border-destructive/50 text-destructive"
              : linkNotice.tone === "warning"
                ? "border-warning/50 text-warning"
                : "border-border text-foreground"
          }`}
        >
          {linkNotice.tone === "info"
            ? <Info className="h-4 w-4 mt-0.5 shrink-0" />
            : <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />}
          <p>{linkNotice.text}</p>
        </div>
      )}

      <Card className="glass-panel border-border animate-fade-in">
        <CardHeader className="border-b border-border">
          <div className="space-y-4">
            {/* Row 1: Search + refresh */}
            <div className="flex gap-2 sm:gap-4">
              <div className="relative flex-1 min-w-0">
                <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                <Input
                  placeholder="Search by job name or path..."
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  className="pl-9 bg-background border-border"
                />
              </div>
              <div className="flex gap-2">
                {hasActiveFilters && (
                  <Button variant="ghost" size="sm" className="gap-1.5 text-muted-foreground" onClick={clearFilters}>
                    <X className="h-3.5 w-3.5" /> Clear
                  </Button>
                )}
                <Button variant="outline" size="icon" className="border-border" onClick={() => refetch()}>
                  <RefreshCw className="h-4 w-4" />
                </Button>
              </div>
            </div>
            {/* Row 2: Filters */}
            <div className="flex flex-col sm:flex-row gap-3">
              <div className="space-y-1 flex-1">
                <Label className="text-xs text-muted-foreground">Job</Label>
                <Select value={jobFilter} onValueChange={setJobFilter}>
                  <SelectTrigger className="bg-background border-border">
                    <SelectValue placeholder="All Jobs" />
                  </SelectTrigger>
                  <SelectContent className="bg-popover border-border">
                    <SelectItem value="all">All Jobs</SelectItem>
                    {jobNames.map((name) => (
                      <SelectItem key={name} value={name}>{name}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1 flex-1">
                <Label className="text-xs text-muted-foreground">Volume</Label>
                <Select value={volumeFilter || "__all__"} onValueChange={(v) => setVolumeFilter(v === "__all__" ? "" : v)}>
                  <SelectTrigger className="bg-background border-border">
                    <SelectValue placeholder="All Volumes" />
                  </SelectTrigger>
                  <SelectContent className="bg-popover border-border">
                    <SelectItem value="__all__">All Volumes</SelectItem>
                    {allVolumes.map((vol) => (
                      <SelectItem key={vol} value={vol}>{vol}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="flex gap-3">
                <div className="space-y-1 flex-1 min-w-0 sm:flex-none">
                  <Label className="text-xs text-muted-foreground">From</Label>
                  <Input type="date" className="bg-background border-border w-full min-w-0 sm:w-[160px]" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} />
                </div>
                <div className="space-y-1 flex-1 min-w-0 sm:flex-none">
                  <Label className="text-xs text-muted-foreground">To</Label>
                  <Input type="date" className="bg-background border-border w-full min-w-0 sm:w-[160px]" value={dateTo} onChange={(e) => setDateTo(e.target.value)} />
                </div>
              </div>
            </div>
          </div>
        </CardHeader>
        <CardContent className="p-0">
          {isLoading ? (
            <div className="p-8 text-center text-muted-foreground">Loading backups...</div>
          ) : filtered.length === 0 ? (
            <div className="p-8 text-center text-muted-foreground">
              {listsError
                ? `Could not load backups: ${listsError.message}`
                : listedBackups.length === 0 ? "No restorable backups found. Run a backup job first." : "No backups match the current filters."}
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="text-muted-foreground cursor-pointer select-none hidden md:table-cell" onClick={() => toggleSort("id")}><div className="flex items-center">ID<SortIcon col="id" /></div></TableHead>
                  <TableHead className="text-muted-foreground cursor-pointer select-none" onClick={() => toggleSort("job_name")}><div className="flex items-center">Job<SortIcon col="job_name" /></div></TableHead>
                  <TableHead className="text-muted-foreground cursor-pointer select-none hidden md:table-cell" onClick={() => toggleSort("status")}><div className="flex items-center">Status<SortIcon col="status" /></div></TableHead>
                  <TableHead className="text-muted-foreground cursor-pointer select-none hidden md:table-cell" onClick={() => toggleSort("size_bytes")}><div className="flex items-center">Size<SortIcon col="size_bytes" /></div></TableHead>
                  <TableHead className="text-muted-foreground cursor-pointer select-none hidden xl:table-cell" onClick={() => toggleSort("duration_seconds")}><div className="flex items-center">Duration<SortIcon col="duration_seconds" /></div></TableHead>
                  <TableHead className="text-muted-foreground cursor-pointer select-none hidden xl:table-cell" onClick={() => toggleSort("volumes")}><div className="flex items-center">Volumes<SortIcon col="volumes" /></div></TableHead>
                  <TableHead className="text-muted-foreground cursor-pointer select-none hidden md:table-cell" onClick={() => toggleSort("started_at")}><div className="flex items-center">Date<SortIcon col="started_at" /></div></TableHead>
                  <TableHead className="text-muted-foreground text-right">Actions</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {sorted.map((backup) => (
                  <TableRow
                    key={backup.id}
                    id={backupRowId(backup.id)}
                    className={`border-border hover:bg-muted/30 ${
                      backup.id === focusBackupId
                        ? "bg-primary/10 hover:bg-primary/15 outline outline-2 -outline-offset-2 outline-primary"
                        : ""
                    }`}
                    {...(backup.id === focusBackupId ? { tabIndex: -1, "aria-current": "true" as const } : {})}
                  >
                    <TableCell className="font-mono text-sm hidden md:table-cell">#{backup.id}</TableCell>
                    <TableCell>
                      <div className="flex items-center gap-3">
                        <div className="h-8 w-8 shrink-0 rounded-lg bg-secondary hidden sm:flex items-center justify-center">
                          <Database className="h-4 w-4 text-muted-foreground" />
                        </div>
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-x-3">
                            <span className="font-medium whitespace-nowrap">{backup.job_name || "Unknown job"}</span>
                            {backup.job_id === null && (
                              <span className="text-xs text-muted-foreground">(job deleted)</span>
                            )}
                          </div>
                          {/* Columns hidden on narrow screens are summarised under the job name. */}
                          <div className="md:hidden mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
                            <span className="font-mono">#{backup.id}</span>
                            <StatusBadge status={backup.status} />
                            <span className="font-mono">{formatSize(backup.size_bytes)}</span>
                            <span>{formatDate(backup.started_at)}</span>
                          </div>
                          <p className="xl:hidden mt-1 text-xs text-muted-foreground [overflow-wrap:anywhere]">
                            {backup.volumes_backed_up.length > 0
                              ? backup.volumes_backed_up.join(", ")
                              : "—"}
                          </p>
                          {backup.status === "success" && backup.error_message && (
                            <p className="mt-1 text-xs text-warning [overflow-wrap:anywhere]">{backup.error_message}</p>
                          )}
                        </div>
                      </div>
                    </TableCell>
                    <TableCell className="hidden md:table-cell">
                      <StatusBadge status={backup.status} />
                    </TableCell>
                    <TableCell className="font-mono text-sm hidden md:table-cell">{formatSize(backup.size_bytes)}</TableCell>
                    <TableCell className="text-sm hidden xl:table-cell">{formatDuration(backup.duration_seconds)}</TableCell>
                    <TableCell className="text-sm text-muted-foreground hidden xl:table-cell [overflow-wrap:anywhere]">
                      {backup.volumes_backed_up.length > 0
                        ? backup.volumes_backed_up.join(", ")
                        : "—"}
                    </TableCell>
                    <TableCell className="text-sm text-muted-foreground hidden md:table-cell">
                      {formatDate(backup.started_at)}
                    </TableCell>
                    <TableCell className="text-right">
                      <div className="flex flex-wrap items-center justify-end gap-2">
                        {busy.has(backup.id) && (
                          <span
                            className="inline-flex items-center gap-1 text-xs text-primary whitespace-nowrap"
                            data-testid={`backup-busy-${backup.id}`}
                          >
                            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
                            {busy.get(backup.id)}
                          </span>
                        )}
                        {!isRestorable(backup) && (
                          <span
                            id={`backup-reason-${backup.id}`}
                            title={WARNING_NOT_RESTORABLE_REASON}
                            className="text-xs text-muted-foreground whitespace-nowrap"
                          >
                            Not restorable
                            <span className="sr-only">: {WARNING_NOT_RESTORABLE_REASON.toLowerCase()}</span>
                          </span>
                        )}
                        <div className="flex shrink-0 items-center gap-2">
                          <Button
                            variant="outline"
                            size="sm"
                            className="gap-1.5 border-border h-10 w-10 p-0 xl:h-9 xl:w-auto xl:px-3"
                            title="Restore"
                            disabled={restoreMutation.isPending || !isRestorable(backup)}
                            aria-describedby={isRestorable(backup) ? undefined : `backup-reason-${backup.id}`}
                            onClick={() => setRestoreTarget(backup)}
                          >
                            <RotateCcw className="h-4 w-4 xl:h-3.5 xl:w-3.5" />
                            <span className="sr-only xl:not-sr-only">Restore</span>
                          </Button>
                          <Button
                            variant="outline"
                            size="sm"
                            className="gap-1.5 border-destructive text-destructive hover:bg-destructive hover:text-destructive-foreground h-10 w-10 p-0 xl:h-9 xl:w-auto xl:px-3"
                            title="Delete"
                            disabled={deleteMutation.isPending}
                            onClick={() => setDeleteId(backup.id)}
                          >
                            <Trash2 className="h-4 w-4 xl:h-3.5 xl:w-3.5" />
                            <span className="sr-only xl:not-sr-only">Delete</span>
                          </Button>
                        </div>
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <RestoreDialog
        backup={restoreTarget}
        onClose={() => setRestoreTarget(null)}
        onRestore={startRestore}
        onDownload={startDownload}
        pending={restoreMutation.isPending || downloadMutation.isPending}
      />

      <AlertDialog open={deleteId !== null} onOpenChange={(open) => !open && setDeleteId(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete Backup</AlertDialogTitle>
            <AlertDialogDescription>
              This will permanently delete the backup file from its storage backend and remove the record from DVBM.
              This action cannot be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={() => { if (deleteId) deleteMutation.mutate(deleteId); }}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={importDialogOpen} onOpenChange={(open) => { if (!open) { setImportDialogOpen(false); setImportJobId(""); } }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Import Existing Backups</AlertDialogTitle>
            <AlertDialogDescription>
              Scan a job's storage backend for existing backup archives and import them as restorable records.
              Select a backup job to scan its configured storage for files matching <code className="text-xs bg-muted px-1 py-0.5 rounded">{"{job_name}"}_{"{timestamp}"}.tar.gz</code>.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <div className="py-2">
            <Label className="text-sm font-medium">Backup Job</Label>
            <Select value={importJobId} onValueChange={setImportJobId}>
              <SelectTrigger className="mt-1.5 bg-background border-border">
                <SelectValue placeholder="Select a job..." />
              </SelectTrigger>
              <SelectContent className="bg-popover border-border">
                {jobs.map((job) => (
                  <SelectItem key={job.id} value={String(job.id)}>{job.name}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={!importJobId || importMutation.isPending}
              onClick={() => {
                if (importJobId) {
                  importMutation.mutate(Number(importJobId));
                }
              }}
            >
              {importMutation.isPending ? "Scanning..." : "Scan & Import"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
