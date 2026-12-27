/**
 * Tool call history tracking.
 *
 * This module manages the history of tool calls for a Veto instance,
 * providing context to validators about previous calls.
 *
 * @module core/history
 */

import { mkdirSync, readFileSync, existsSync } from 'node:fs';
import { appendFile } from 'node:fs/promises';
import { dirname } from 'node:path';
import type {
  DecisionExportFormat,
  DecisionExportRecord,
  ToolCallHistoryEntry,
} from '../types/config.js';
import { computeChainHash, GENESIS_HASH } from '../audit/chain.js';
import { CallHistory, type CallHistoryOptions } from './call-history.js';

/**
 * Options for the history tracker.
 */
export interface HistoryTrackerOptions extends CallHistoryOptions {
  /** Append-only audit log configuration */
  auditLog?: {
    enabled: boolean;
    /** Defaults to .veto/audit.log */
    path?: string;
  };
}

/**
 * A history that can be exported, and also kept in a file.
 */
export class HistoryTracker extends CallHistory {
  private readonly auditLogPath: string | null;
  private prevHash: string = GENESIS_HASH;
  private pendingWrite: Promise<void> = Promise.resolve();

  constructor(options: HistoryTrackerOptions) {
    super(options);

    if (options.auditLog?.enabled) {
      this.auditLogPath = options.auditLog.path ?? '.veto/audit.log';
      try {
        mkdirSync(dirname(this.auditLogPath), { recursive: true });
      } catch {
        // If we can't create the dir, writes will fail and be caught per-record.
      }
      this.prevHash = this.recoverPrevHash();
    } else {
      this.auditLogPath = null;
    }
  }

  override add(entry: ToolCallHistoryEntry): void {
    super.add(entry);

    if (this.auditLogPath !== null) {
      this.appendAuditRecord(this.snapshotEntry(entry));
    }
  }

  private entryToExportRecord(entry: ToolCallHistoryEntry): DecisionExportRecord {
    const metadata = entry.validationResult.metadata;
    return {
      timestamp: entry.timestamp.toISOString(),
      tool_name: entry.toolName,
      arguments: entry.arguments,
      policy_version: this.extractMetadataString(metadata, ['policyVersion', 'policy_version']),
      rule_id: this.extractMetadataString(metadata, ['ruleId', 'rule_id']),
      decision: entry.validationResult.decision,
      reason: entry.validationResult.reason ?? null,
    };
  }

  private appendAuditRecord(entry: ToolCallHistoryEntry): void {
    const record = this.entryToExportRecord(entry);
    const hash = computeChainHash(this.prevHash, record);
    this.prevHash = hash;

    this.pendingWrite = this.pendingWrite.then(() =>
      appendFile(
        this.auditLogPath!,
        JSON.stringify({ ...record, chain_hash: hash }) + '\n',
        'utf-8',
      ).catch((err) => {
        this.logger.warn('Audit log write failed — continuing without audit record', {
          error: err instanceof Error ? err.message : String(err),
          path: this.auditLogPath,
        });
      }),
    );
  }

  /** Await all pending audit log writes. Useful in tests and graceful shutdown. */
  async flushAuditLog(): Promise<void> {
    await this.pendingWrite;
  }

  private recoverPrevHash(): string {
    if (!this.auditLogPath || !existsSync(this.auditLogPath)) return GENESIS_HASH;
    try {
      const content = readFileSync(this.auditLogPath, 'utf-8');
      const lines = content.trimEnd().split('\n');
      const lastLine = lines[lines.length - 1];
      if (!lastLine) return GENESIS_HASH;
      const parsed = JSON.parse(lastLine) as Record<string, unknown>;
      if (typeof parsed['chain_hash'] === 'string') return parsed['chain_hash'];
    } catch {
      // Corrupted or empty file — start fresh
    }
    return GENESIS_HASH;
  }

  /**
   * Export decision history as JSON or CSV.
   */
  exportDecisions(format: DecisionExportFormat = 'json'): string {
    const records = this.toExportRecords();

    if (format === 'json') {
      return JSON.stringify(records, null, 2);
    }

    if (format === 'csv') {
      return this.toCsv(records);
    }

    throw new Error(`Unsupported decision export format: ${String(format)}`);
  }

  private toExportRecords(): DecisionExportRecord[] {
    let prevHash = GENESIS_HASH;
    return this.entries.map((entry) => {
      const record = this.entryToExportRecord(entry);
      const hash = computeChainHash(prevHash, record);
      prevHash = hash;
      return { ...record, chain_hash: hash };
    });
  }

  private extractMetadataString(
    metadata: Record<string, unknown> | undefined,
    keys: string[]
  ): string | null {
    if (!metadata) {
      return null;
    }

    for (const key of keys) {
      const value = metadata[key];

      if (typeof value === 'string' && value.trim().length > 0) {
        return value;
      }

      if (typeof value === 'number' || typeof value === 'boolean') {
        return String(value);
      }
    }

    return null;
  }

  private toCsv(records: DecisionExportRecord[]): string {
    const header = [
      'timestamp',
      'tool_name',
      'arguments',
      'policy_version',
      'rule_id',
      'decision',
      'reason',
    ];

    const rows = records.map((record) => [
      record.timestamp,
      record.tool_name,
      JSON.stringify(record.arguments),
      record.policy_version ?? '',
      record.rule_id ?? '',
      record.decision,
      record.reason ?? '',
    ]);

    return [header, ...rows]
      .map((row) => row.map((value) => this.escapeCsvCell(value)).join(','))
      .join('\n');
  }

  private escapeCsvCell(value: string): string {
    if (
      value.includes(',')
      || value.includes('"')
      || value.includes('\n')
      || value.includes('\r')
    ) {
      return `"${value.replace(/"/g, '""')}"`;
    }

    return value;
  }
}

export type { HistoryStats } from './call-history.js';
