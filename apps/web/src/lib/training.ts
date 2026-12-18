import type { PreflightRequest } from '@/api/types'

export type TrainingBudget = 'quick' | 'standard' | 'deep'
export interface TrainingConfig {
  algorithm: string
  budget: TrainingBudget
  device: 'auto' | 'cpu' | 'cuda'
  riskProfile: string
  capital: number
  buyPercent: number
  sellPercent: number
  slippageBps: number
}

export function defaults(): TrainingConfig {
  return { algorithm: 'PPO', budget: 'standard', device: 'auto', riskProfile: 'default',
    capital: 1_000_000, buyPercent: 0, sellPercent: 0.03, slippageBps: 2 }
}

function bpsOf(percent: number): string {
  return String(Number((percent * 100).toFixed(4)))
}

export function trainingRequest(config: TrainingConfig, dataset: string): PreflightRequest {
  return {
    dataset, algorithms: [config.algorithm], auto_training: true,
    budget: config.budget, device: config.device, risk_profile: config.riskProfile,
    capital: String(config.capital), buy_bps: bpsOf(config.buyPercent),
    sell_bps: bpsOf(config.sellPercent), slippage_bps: config.slippageBps,
  }
}
