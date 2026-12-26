import { database } from "./database.js";

export type ArchiveJobStatus = "pending" | "succeeded" | "failed" | "exhausted";

export interface ArchiveJobRecord {
  conversationId: string;
  targetMessageCount: number;
  status: ArchiveJobStatus;
  attempts: number;
  maxAttempts: number;
  lastError: string | null;
  nextRetryAt: string | null;
  createdAt: string;
  updatedAt: string;
}

interface ArchiveJobRow {
  conversation_id: string;
  target_message_count: number;
  status: ArchiveJobStatus;
  attempts: number;
  max_attempts: number;
  last_error: string | null;
  next_retry_at: string | null;
  created_at: string;
  updated_at: string;
}

export const DEFAULT_MAX_ARCHIVE_ATTEMPTS = 3;
const RETRY_DELAYS_MS = [30_000, 120_000, 300_000];

function toRecord(row: ArchiveJobRow): ArchiveJobRecord {
  return {
    conversationId: row.conversation_id,
    targetMessageCount: row.target_message_count,
    status: row.status,
    attempts: row.attempts,
    maxAttempts: row.max_attempts,
    lastError: row.last_error,
    nextRetryAt: row.next_retry_at,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
}

export function getArchiveJob(conversationId: string): ArchiveJobRecord | undefined {
  const row = database
    .prepare("SELECT * FROM archive_jobs WHERE conversation_id = ?")
    .get(conversationId) as ArchiveJobRow | undefined;
  return row ? toRecord(row) : undefined;
}

export function listArchiveJobs(status?: ArchiveJobStatus): ArchiveJobRecord[] {
  const rows = (
    status
      ? database
          .prepare("SELECT * FROM archive_jobs WHERE status = ? ORDER BY updated_at DESC")
          .all(status)
      : database
          .prepare("SELECT * FROM archive_jobs ORDER BY updated_at DESC")
          .all()
  ) as ArchiveJobRow[];
  return rows.map(toRecord);
}

export function listRetryableArchiveJobs(nowIso = new Date().toISOString()): ArchiveJobRecord[] {
  const rows = database
    .prepare(`
      SELECT * FROM archive_jobs
      WHERE status IN ('pending', 'failed')
        AND attempts < max_attempts
        AND (next_retry_at IS NULL OR next_retry_at <= ?)
      ORDER BY updated_at ASC
    `)
    .all(nowIso) as ArchiveJobRow[];
  return rows.map(toRecord);
}

export function recordArchiveJobPending(
  conversationId: string,
  targetMessageCount: number,
  maxAttempts = DEFAULT_MAX_ARCHIVE_ATTEMPTS,
): ArchiveJobRecord {
  const now = new Date().toISOString();
  database
    .prepare(`
      INSERT INTO archive_jobs (
        conversation_id, target_message_count, status, attempts, max_attempts,
        last_error, next_retry_at, created_at, updated_at
      ) VALUES (?, ?, 'pending', 0, ?, NULL, NULL, ?, ?)
      ON CONFLICT(conversation_id) DO UPDATE SET
        target_message_count = excluded.target_message_count,
        status = CASE
          WHEN archive_jobs.target_message_count = excluded.target_message_count
            AND archive_jobs.status = 'succeeded'
          THEN 'succeeded'
          ELSE 'pending'
        END,
        attempts = CASE
          WHEN archive_jobs.target_message_count != excluded.target_message_count THEN 0
          ELSE archive_jobs.attempts
        END,
        max_attempts = excluded.max_attempts,
        last_error = CASE
          WHEN archive_jobs.target_message_count != excluded.target_message_count THEN NULL
          ELSE archive_jobs.last_error
        END,
        next_retry_at = NULL,
        updated_at = excluded.updated_at
    `)
    .run(conversationId, targetMessageCount, maxAttempts, now, now);
  return getArchiveJob(conversationId)!;
}

export function recordArchiveJobSucceeded(
  conversationId: string,
  targetMessageCount: number,
): ArchiveJobRecord {
  const now = new Date().toISOString();
  database
    .prepare(`
      INSERT INTO archive_jobs (
        conversation_id, target_message_count, status, attempts, max_attempts,
        last_error, next_retry_at, created_at, updated_at
      ) VALUES (?, ?, 'succeeded', 1, ?, NULL, NULL, ?, ?)
      ON CONFLICT(conversation_id) DO UPDATE SET
        target_message_count = excluded.target_message_count,
        status = 'succeeded',
        attempts = archive_jobs.attempts + 1,
        last_error = NULL,
        next_retry_at = NULL,
        updated_at = excluded.updated_at
    `)
    .run(conversationId, targetMessageCount, DEFAULT_MAX_ARCHIVE_ATTEMPTS, now, now);
  return getArchiveJob(conversationId)!;
}

export function recordArchiveJobFailure(
  conversationId: string,
  targetMessageCount: number,
  error: unknown,
  maxAttempts = DEFAULT_MAX_ARCHIVE_ATTEMPTS,
): ArchiveJobRecord {
  const nowMs = Date.now();
  const now = new Date(nowMs).toISOString();
  const existing = getArchiveJob(conversationId);
  const resetCount = !existing || existing.targetMessageCount !== targetMessageCount;
  const attempts = (resetCount ? 0 : existing.attempts) + 1;
  const effectiveMax = resetCount ? maxAttempts : existing.maxAttempts;
  const status: ArchiveJobStatus = attempts >= effectiveMax ? "exhausted" : "failed";
  const delayMs = RETRY_DELAYS_MS[Math.min(attempts - 1, RETRY_DELAYS_MS.length - 1)];
  const nextRetryAt = status === "failed" ? new Date(nowMs + delayMs).toISOString() : null;
  const message = (error instanceof Error ? error.message : String(error)).slice(0, 1000);

  database
    .prepare(`
      INSERT INTO archive_jobs (
        conversation_id, target_message_count, status, attempts, max_attempts,
        last_error, next_retry_at, created_at, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(conversation_id) DO UPDATE SET
        target_message_count = excluded.target_message_count,
        status = excluded.status,
        attempts = excluded.attempts,
        max_attempts = excluded.max_attempts,
        last_error = excluded.last_error,
        next_retry_at = excluded.next_retry_at,
        updated_at = excluded.updated_at
    `)
    .run(conversationId, targetMessageCount, status, attempts, effectiveMax, message, nextRetryAt, now, now);
  return getArchiveJob(conversationId)!;
}

export function getArchiveJobCounts() {
  const rows = database
    .prepare("SELECT status, COUNT(*) AS count FROM archive_jobs GROUP BY status")
    .all() as Array<{ status: ArchiveJobStatus; count: number }>;
  const counts = { pending: 0, succeeded: 0, failed: 0, exhausted: 0 };
  for (const row of rows) {
    counts[row.status] = row.count;
  }
  return counts;
}
