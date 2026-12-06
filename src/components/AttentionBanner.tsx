import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { toast } from "sonner";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { acknowledgeJobAttention, fetchJobs } from "@/api";
import { jobsNeedingAttention } from "@/lib/jobAttention";

/**
 * Jobs a restore left with incomplete volumes. Their scheduled backups and
 * retention are paused until the user confirms the fix here. Shows nothing
 * when every job is healthy. With `jobId`, only that job.
 */
export function AttentionBanner({ jobId }: { jobId?: number }) {
  const queryClient = useQueryClient();
  const { data: jobs = [] } = useQuery({ queryKey: ["jobs"], queryFn: fetchJobs });
  const flagged = jobsNeedingAttention(jobs).filter((j) => jobId === undefined || j.id === jobId);

  const resume = useMutation({
    mutationFn: acknowledgeJobAttention,
    onSuccess: (res) => {
      toast.success(res.message);
      queryClient.invalidateQueries({ queryKey: ["jobs"] });
      queryClient.invalidateQueries({ queryKey: ["job-stats"] });
    },
    onError: (err: Error) => toast.error(err.message),
  });

  if (flagged.length === 0) return null;

  return (
    <div className="space-y-3 mb-6">
      {flagged.map((job) => (
        <Alert key={job.id} variant="destructive" data-testid={`attention-${job.id}`}>
          <AlertTriangle className="h-4 w-4" />
          <AlertTitle>{job.name} needs attention</AlertTitle>
          <AlertDescription>
            <p>{job.attention_reason}</p>
            <p className="mt-1">
              Scheduled backups and retention for this job are paused, so a backup of incomplete data cannot replace
              your good backups. Restore again or repair the volumes, start the containers, then resume.
            </p>
            <Button
              size="sm"
              variant="outline"
              className="mt-3"
              disabled={resume.isPending}
              onClick={() => resume.mutate(job.id)}
            >
              I've fixed it, resume
            </Button>
          </AlertDescription>
        </Alert>
      ))}
    </div>
  );
}
