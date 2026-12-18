import { describe, expect, it } from 'vitest'
import { defaults, trainingRequest } from './training'

describe('automatic training', () => {
  it('sends independent commissions in basis points', () => {
    const input=trainingRequest(defaults(), 'archive')
    expect(input.buy_bps).toBe('0')
    expect(input.sell_bps).toBe('3')
    expect(input).not.toHaveProperty('commission_bps')
  })
  it('does not send manual features, architecture or research presets', () => {
    const input=trainingRequest(defaults(), 'archive')
    expect(input.auto_training).toBe(true)
    expect(input.algorithms).toEqual(['PPO'])
    for(const key of ['preset','graph','research_preset','params','horizon_bars','interval_min'])
      expect(input).not.toHaveProperty(key)
  })
  it('preserves selected device, compute budget, model and risk', () => {
    expect(trainingRequest({...defaults(),algorithm:'SAC',budget:'deep',device:'cuda',riskProfile:'concentrated'},'archive'))
      .toMatchObject({dataset:'archive',algorithms:['SAC'],budget:'deep',device:'cuda',risk_profile:'concentrated'})
  })
})
