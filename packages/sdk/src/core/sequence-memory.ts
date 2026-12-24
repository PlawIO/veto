/**
 * Remembers which `blocked_by` constraints earlier calls met.
 *
 * The call history keeps the last 100 calls, and a rule such as "no email after
 * reading secrets" has to hold for longer than that. Only the time of the latest
 * matching call is kept for each constraint, so this stays small in a process
 * that runs for weeks.
 *
 * @module core/sequence-memory
 */

import type { ToolCallHistoryEntry } from '../types/config.js';
import type { Rule, RuleSequenceConstraint } from '../rules/types.js';

export type SequenceKind = 'blocked_by' | 'requires';

/** Constraints with the same content share what was remembered, also after the rules were reloaded. */
function keyOf(constraint: RuleSequenceConstraint): string {
  return JSON.stringify({ ...constraint, within: undefined });
}

/**
 * Whether an earlier call can count. A denied call never ran. One that still
 * waits for an approval may have run, which is enough to block a later call but
 * not to satisfy a requirement.
 */
export function countsForSequence(decision: string | undefined, kind: SequenceKind): boolean {
  return decision !== 'deny' && !(kind === 'requires' && decision === 'require_approval');
}

export class SequenceMemory {
  private readonly latest = new Map<string, number>();

  constructor(private readonly meets: (constraint: RuleSequenceConstraint, entry: ToolCallHistoryEntry) => boolean) {}

  record(entry: ToolCallHistoryEntry, rules: readonly Rule[]): void {
    for (const constraint of rules.flatMap((rule) => rule.blocked_by ?? [])) {
      if (this.isMet(constraint, entry)) this.latest.set(keyOf(constraint), entry.timestamp.getTime());
    }
  }

  /** When a call last met this constraint, in milliseconds since 1970. */
  lastMet(constraint: RuleSequenceConstraint): number | undefined {
    return this.latest.get(keyOf(constraint));
  }

  clear(): void {
    this.latest.clear();
  }

  private isMet(constraint: RuleSequenceConstraint, entry: ToolCallHistoryEntry): boolean {
    try {
      return this.meets(constraint, entry);
    } catch {
      return true;
    }
  }
}
