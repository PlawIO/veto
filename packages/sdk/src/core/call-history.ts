/**
 * Keeps the calls Veto has checked, in memory.
 *
 * The browser version uses this too, so nothing here can need a Node module.
 *
 * @module core/call-history
 */

import type { ToolCallHistoryEntry, ValidationResult } from '../types/config.js';
import type { Logger } from '../utils/logger.js';
import { isOtherCall } from './sequence-memory.js';

export interface CallHistoryOptions {
  /** Maximum number of entries to keep */
  maxSize: number;
  /** Logger instance */
  logger: Logger;
  /** Called with every entry, also the ones that will be removed again */
  onAdd?: (entry: ToolCallHistoryEntry) => void;
}

/**
 * Tracks the history of tool calls for context.
 */
export class CallHistory {
  protected readonly entries: ToolCallHistoryEntry[] = [];
  protected readonly logger: Logger;
  private readonly maxSize: number;
  private readonly onAdd?: (entry: ToolCallHistoryEntry) => void;

  constructor(options: CallHistoryOptions) {
    this.maxSize = options.maxSize;
    this.logger = options.logger;
    this.onAdd = options.onAdd;
  }

  /**
   * Add an entry to the history.
   *
   * If the history exceeds maxSize, the oldest entry is removed.
   *
   * @param entry - The history entry to add
   */
  add(entry: ToolCallHistoryEntry): void {
    const snapshotEntry = this.snapshotEntry(entry);

    this.entries.push(snapshotEntry);
    this.onAdd?.(snapshotEntry);

    // Remove oldest entries if we exceed max size
    while (this.entries.length > this.maxSize) {
      const removed = this.entries.shift();
      if (removed) {
        this.logger.debug('History entry evicted due to size limit', {
          evictedTool: removed.toolName,
          historySize: this.entries.length,
        });
      }
    }

    this.logger.debug('History entry added', {
      toolName: snapshotEntry.toolName,
      decision: snapshotEntry.validationResult.decision,
      historySize: this.entries.length,
    });
  }

  /**
   * Record a tool call in the history.
   *
   * Convenience method that creates a history entry.
   *
   * @param toolName - Name of the tool called
   * @param args - Arguments passed to the tool
   * @param result - Validation result
   * @param durationMs - Optional execution duration
   * @param wrappedCallId - Shared by the checks of one call
   */
  record(
    toolName: string,
    args: Record<string, unknown>,
    result: ValidationResult,
    durationMs?: number,
    wrappedCallId?: string
  ): void {
    this.add({
      toolName,
      arguments: args,
      validationResult: result,
      timestamp: new Date(),
      durationMs,
      ...(wrappedCallId === undefined ? {} : { wrappedCallId }),
    });
  }

  protected snapshotEntry(entry: ToolCallHistoryEntry): ToolCallHistoryEntry {
    return {
      ...entry,
      arguments: this.cloneValue(entry.arguments),
      validationResult: this.cloneValue(entry.validationResult),
      timestamp: new Date(entry.timestamp),
    };
  }

  private cloneValue<T>(value: T): T {
    const structuredCloneImpl = globalThis.structuredClone as
      | ((value: T) => T)
      | undefined;

    if (structuredCloneImpl) {
      try {
        return structuredCloneImpl(value);
      } catch {
        // Fall through to a safer but less expressive clone strategy.
      }
    }

    try {
      return JSON.parse(JSON.stringify(value)) as T;
    } catch {
      if (Array.isArray(value)) {
        return [...value] as T;
      }
      if (value && typeof value === 'object') {
        return { ...(value as Record<string, unknown>) } as T;
      }
      return value;
    }
  }

  /**
   * Get all history entries.
   *
   * Returns a frozen copy to prevent external modification.
   *
   * @param exceptCallId - The `wrappedCallId` of a call to leave out
   */
  getAll(exceptCallId?: string): readonly ToolCallHistoryEntry[] {
    return Object.freeze(
      this.entries
        .filter((entry) => isOtherCall(entry, exceptCallId))
        .map((entry) => this.snapshotEntry(entry))
    );
  }

  /**
   * Get the last N entries.
   *
   * @param count - Number of entries to retrieve
   */
  getLast(count: number): readonly ToolCallHistoryEntry[] {
    return Object.freeze(
      this.entries.slice(-count).map((entry) => this.snapshotEntry(entry))
    );
  }

  /**
   * Get entries for a specific tool.
   *
   * @param toolName - Name of the tool to filter by
   */
  getByTool(toolName: string): readonly ToolCallHistoryEntry[] {
    return Object.freeze(
      this.entries
        .filter((entry) => entry.toolName === toolName)
        .map((entry) => this.snapshotEntry(entry))
    );
  }

  /**
   * Get entries within a time range.
   *
   * @param since - Start of the time range
   * @param until - End of the time range (defaults to now)
   */
  getByTimeRange(
    since: Date,
    until: Date = new Date()
  ): readonly ToolCallHistoryEntry[] {
    return Object.freeze(
      this.entries
        .filter((entry) => entry.timestamp >= since && entry.timestamp <= until)
        .map((entry) => this.snapshotEntry(entry))
    );
  }

  /**
   * Get entries that were denied.
   */
  getDenied(): readonly ToolCallHistoryEntry[] {
    return Object.freeze(
      this.entries
        .filter((entry) => entry.validationResult.decision === 'deny')
        .map((entry) => this.snapshotEntry(entry))
    );
  }

  /**
   * Get the count of entries.
   */
  size(): number {
    return this.entries.length;
  }

  /**
   * Clear all history entries.
   */
  clear(): void {
    const previousSize = this.entries.length;
    this.entries.length = 0;
    this.logger.debug('History cleared', { previousSize });
  }

  /**
   * Get statistics about the history.
   */
  getStats(): HistoryStats {
    const toolCounts: Record<string, number> = {};
    let allowedCount = 0;
    let deniedCount = 0;
    let modifiedCount = 0;

    for (const entry of this.entries) {
      toolCounts[entry.toolName] = (toolCounts[entry.toolName] ?? 0) + 1;

      switch (entry.validationResult.decision) {
        case 'allow':
          allowedCount++;
          break;
        case 'deny':
          deniedCount++;
          break;
        case 'modify':
          modifiedCount++;
          break;
      }
    }

    return {
      totalCalls: this.entries.length,
      allowedCalls: allowedCount,
      deniedCalls: deniedCount,
      modifiedCalls: modifiedCount,
      callsByTool: toolCounts,
    };
  }
}

/**
 * Statistics about tool call history.
 */
export interface HistoryStats {
  /** Total number of tool calls */
  totalCalls: number;
  /** Number of allowed calls */
  allowedCalls: number;
  /** Number of denied calls */
  deniedCalls: number;
  /** Number of modified calls */
  modifiedCalls: number;
  /** Count of calls per tool */
  callsByTool: Record<string, number>;
}
