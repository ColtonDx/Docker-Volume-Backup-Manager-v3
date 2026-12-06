import { describe, it, expect, vi } from "vitest";
import { confirmRunDespiteAttention, jobsNeedingAttention } from "./jobAttention";

const healthy = { name: "web", attention_reason: null };
const flagged = { name: "db", attention_reason: "A restore left volume(s) db incomplete." };

describe("jobAttention", () => {
  it("finds flagged jobs", () => {
    expect(jobsNeedingAttention([healthy, flagged])).toEqual([flagged]);
  });

  it("does not ask for healthy jobs", () => {
    const confirm = vi.fn(() => false);
    expect(confirmRunDespiteAttention([healthy], confirm)).toBe(true);
    expect(confirm).not.toHaveBeenCalled();
  });

  it("asks before running a flagged job and respects the answer", () => {
    const no = vi.fn(() => false);
    expect(confirmRunDespiteAttention([healthy, flagged], no)).toBe(false);
    expect(no).toHaveBeenCalledWith(expect.stringMatching(/db needs attention/));
    expect(confirmRunDespiteAttention([flagged], () => true)).toBe(true);
  });
});
