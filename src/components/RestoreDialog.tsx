import { useEffect, useMemo, useState } from "react";
import { Download, RotateCcw, CopyPlus, Loader2 } from "lucide-react";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import type { BackupRecord, RestoreRequest } from "@/api/types";
import { buildVolumeMap, defaultNewName, type VolumeTargetRow } from "@/lib/restoreTargets";

export type RestoreChoice = "original" | "new" | "download";

interface RestoreDialogProps {
  /** The backup to restore; the dialog is open while this is set. */
  backup: BackupRecord | null;
  onClose: () => void;
  /**
   * Start the restore. If this returns a promise, the dialog stays open with
   * its button showing progress until it settles, and closes once it resolves
   * (a rejection keeps it open, so the choice can be retried).
   */
  onRestore: (backupId: number, body: RestoreRequest) => void | Promise<unknown>;
  /** Start the download; a returned promise is handled as for onRestore. */
  onDownload: (backupId: number) => void | Promise<unknown>;
  pending?: boolean;
}

function initialRows(backup: BackupRecord | null): VolumeTargetRow[] {
  if (!backup) return [];
  if (backup.volumes_backed_up.length === 0) {
    // Imported records do not list their volumes: the user names the one to restore.
    return [{ source: "", target: "", include: true }];
  }
  return backup.volumes_backed_up.map((v) => ({ source: v, target: defaultNewName(v), include: true }));
}

/** Imported records list no volumes, so the backend refuses an original-volume restore. */
function isUnlisted(backup: BackupRecord | null): boolean {
  return backup !== null && backup.volumes_backed_up.length === 0;
}

function initialChoice(backup: BackupRecord | null): RestoreChoice {
  return isUnlisted(backup) ? "new" : "original";
}

export function RestoreDialog({ backup, onClose, onRestore, onDownload, pending }: RestoreDialogProps) {
  const [choice, setChoice] = useState<RestoreChoice>(() => initialChoice(backup));
  const [rows, setRows] = useState<VolumeTargetRow[]>(() => initialRows(backup));
  const [submitting, setSubmitting] = useState(false);

  // Reset whenever a different backup is opened.
  useEffect(() => {
    setChoice(initialChoice(backup));
    setRows(initialRows(backup));
    setSubmitting(false);
  }, [backup]);

  const busy = submitting || pending === true;

  const unlisted = isUnlisted(backup);
  const { map, errors } = useMemo(() => buildVolumeMap(rows), [rows]);
  const newReady = Object.keys(map).length > 0 && Object.keys(errors).length === 0;

  const updateRow = (i: number, patch: Partial<VolumeTargetRow>) =>
    setRows((prev) => prev.map((r, j) => (j === i ? { ...r, ...patch } : r)));

  const submit = () => {
    if (!backup || busy) return;
    let started: void | Promise<unknown>;
    if (choice === "download") {
      started = onDownload(backup.id);
    } else if (choice === "new") {
      if (!newReady) return;
      started = onRestore(backup.id, { target: "new", volume_map: map });
    } else {
      if (unlisted) return;
      started = onRestore(backup.id, { target: "original" });
    }
    if (!started) {
      onClose();
      return;
    }
    setSubmitting(true);
    started.then(
      () => {
        setSubmitting(false);
        onClose();
      },
      () => setSubmitting(false), // the caller reports the error; stay open to retry
    );
  };

  const startingLabel = (
    <>
      <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> Starting…
    </>
  );

  return (
    <AlertDialog open={backup !== null} onOpenChange={(open) => !open && onClose()}>
      <AlertDialogContent className="max-w-xl">
        <AlertDialogHeader>
          <AlertDialogTitle>Restore Backup{backup ? ` #${backup.id}` : ""}</AlertDialogTitle>
          <AlertDialogDescription>Choose where to restore this backup to.</AlertDialogDescription>
        </AlertDialogHeader>

        <RadioGroup
          value={choice}
          onValueChange={(v) => setChoice(v as RestoreChoice)}
          className="gap-3"
          aria-label="Restore to"
        >
          <div className="flex items-start gap-3">
            <RadioGroupItem value="original" id="restore-original" className="mt-0.5" disabled={unlisted} />
            <Label
              htmlFor="restore-original"
              className={`font-normal leading-snug ${unlisted ? "opacity-60 cursor-not-allowed" : "cursor-pointer"}`}
            >
              <span className="font-medium">Original volume{backup && backup.volumes_backed_up.length > 1 ? "s" : ""}</span>
              <span className="block text-xs text-muted-foreground">
                {unlisted
                  ? "Not available: this backup was imported, so there is no record of which volumes it holds."
                  : "Overwrite the volumes this backup came from."}
              </span>
            </Label>
          </div>
          <div className="flex items-start gap-3">
            <RadioGroupItem value="new" id="restore-new" className="mt-0.5" />
            <Label htmlFor="restore-new" className="font-normal leading-snug cursor-pointer">
              <span className="font-medium">New volume{backup && backup.volumes_backed_up.length > 1 ? "s" : ""}</span>
              <span className="block text-xs text-muted-foreground">
                Restore into new Docker volumes. Nothing existing is changed or stopped.
              </span>
            </Label>
          </div>
          <div className="flex items-start gap-3">
            <RadioGroupItem value="download" id="restore-download" className="mt-0.5" />
            <Label htmlFor="restore-download" className="font-normal leading-snug cursor-pointer">
              <span className="font-medium">Download</span>
              <span className="block text-xs text-muted-foreground">Save the backup archive (.tar.gz) to this computer.</span>
            </Label>
          </div>
        </RadioGroup>

        {choice === "original" && (
          <p className="text-sm rounded-md border border-destructive/40 bg-destructive/5 p-3 text-destructive" role="alert">
            This will stop the matching containers, restore the volume data from this backup, and restart the
            containers. This action will overwrite current volume data.
          </p>
        )}

        {choice === "new" && (
          <div className="space-y-3">
            {unlisted && (
              <p className="text-xs text-muted-foreground">
                This backup does not record which volumes it contains. Enter the name of a volume in the archive
                and the new volume to restore it into.
              </p>
            )}
            {rows.map((row, i) => (
              <div key={i} className="space-y-1">
                {/* On phones the new name goes on its own line under the source volume. */}
                <div className="flex flex-wrap items-center gap-2 sm:flex-nowrap">
                  {!unlisted && (
                    <Checkbox
                      checked={row.include}
                      onCheckedChange={(c) => updateRow(i, { include: c === true })}
                      aria-label={`Restore ${row.source}`}
                    />
                  )}
                  {unlisted ? (
                    <Input
                      aria-label="Volume in backup"
                      placeholder="volume in backup"
                      value={row.source}
                      onChange={(e) =>
                        updateRow(i, {
                          source: e.target.value,
                          target: e.target.value.trim() ? defaultNewName(e.target.value.trim()) : "",
                        })
                      }
                      className="bg-background border-border font-mono text-sm max-sm:w-auto max-sm:min-w-0 max-sm:flex-1"
                    />
                  ) : (
                    <span className="font-mono text-sm min-w-0 truncate max-sm:flex-1" title={row.source}>{row.source}</span>
                  )}
                  <span className="text-muted-foreground">→</span>
                  <Input
                    aria-label={`New volume name for ${row.source || "volume"}`}
                    value={row.target}
                    disabled={!row.include}
                    onChange={(e) => updateRow(i, { target: e.target.value })}
                    className="bg-background border-border font-mono text-sm max-sm:basis-full"
                  />
                </div>
                {errors[i] && <p className="text-xs text-destructive">{errors[i]}</p>}
              </div>
            ))}
            <p className="text-xs text-muted-foreground">
              A new volume must not exist yet; the restore is refused rather than overwrite one.
            </p>
          </div>
        )}

        {choice === "download" && (
          <p className="text-sm text-muted-foreground">
            The archive is downloaded exactly as stored. Restore it by hand with{" "}
            <code className="text-xs bg-muted px-1 py-0.5 rounded">tar -xzf</code>; it holds one folder per volume.
          </p>
        )}

        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          {choice === "original" && (
            <Button variant="destructive" className="gap-1.5" disabled={busy} aria-busy={busy} onClick={submit}>
              {busy ? startingLabel : <><RotateCcw className="h-4 w-4" /> Restore and overwrite</>}
            </Button>
          )}
          {choice === "new" && (
            <Button className="gap-1.5" disabled={busy || !newReady} aria-busy={busy} onClick={submit}>
              {busy ? (
                startingLabel
              ) : (
                <>
                  <CopyPlus className="h-4 w-4" /> Restore to new volume{rows.filter((r) => r.include).length > 1 ? "s" : ""}
                </>
              )}
            </Button>
          )}
          {choice === "download" && (
            <Button className="gap-1.5" disabled={busy} aria-busy={busy} onClick={submit}>
              {busy ? startingLabel : <><Download className="h-4 w-4" /> Download</>}
            </Button>
          )}
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
