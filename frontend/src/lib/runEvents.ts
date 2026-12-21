/**
 * Strict Zod schemas for `/ws/control` v2 messages (Phase 4).
 * Rejects extra fields and non-boolean approvals.
 */

import { z } from 'zod';

export const EffectStatusSchema = z.enum(['none', 'issued', 'verified', 'unknown']);

export const ComputerUseAcceptedSchema = z
  .object({
    v: z.literal(2),
    type: z.literal('computer_use_accepted'),
    request_id: z.string().min(1),
    run_id: z.string().min(1),
    task_id: z.string().min(1),
    seq: z.number().int().min(1),
    revision: z.number().int().min(1),
    deadline_ms: z.number().int().min(1000),
  })
  .strict();

export const ComputerUseProgressV2Schema = z
  .object({
    v: z.literal(2),
    type: z.literal('computer_use_progress'),
    request_id: z.string().min(1),
    run_id: z.string().min(1),
    seq: z.number().int().min(1),
    revision: z.number().int().min(1),
    phase: z.string().min(1),
    turn: z.number().int().min(0),
    action_index: z.number().int().min(0),
    max_steps: z.number().int().min(1),
    action: z.string().nullable().optional(),
    effect: EffectStatusSchema.optional(),
    elapsed_ms: z.number().min(0),
    detail: z.string(),
  })
  .strict();

export const RunHeartbeatSchema = z
  .object({
    v: z.literal(2),
    type: z.literal('run_heartbeat'),
    run_id: z.string().min(1),
    revision: z.number().int().min(1),
    seq: z.number().int().min(1),
    elapsed_ms: z.number().min(0),
  })
  .strict();

export const ComputerUseConfirmV2Schema = z
  .object({
    v: z.literal(2),
    type: z.literal('computer_use_confirm'),
    request_id: z.string().min(1),
    run_id: z.string().min(1),
    seq: z.number().int().min(1),
    revision: z.number().int().min(1),
    confirm_id: z.string().min(1),
    action_id: z.string().min(1),
    action: z.string().min(1),
    target: z.string(),
    effect_preview: z.string(),
    expires_in_ms: z.number().int().min(1000),
  })
  .strict();

export const ComputerUseSteeredSchema = z
  .object({
    v: z.literal(2),
    type: z.literal('computer_use_steered'),
    run_id: z.string().min(1),
    revision: z.number().int().min(1),
    seq: z.number().int().min(1),
    state: z.string().min(1),
  })
  .strict();

export type ComputerUseAccepted = z.infer<typeof ComputerUseAcceptedSchema>;
export type ComputerUseProgressV2 = z.infer<typeof ComputerUseProgressV2Schema>;
export type RunHeartbeat = z.infer<typeof RunHeartbeatSchema>;
export type ComputerUseConfirmV2 = z.infer<typeof ComputerUseConfirmV2Schema>;
export type ComputerUseSteered = z.infer<typeof ComputerUseSteeredSchema>;
