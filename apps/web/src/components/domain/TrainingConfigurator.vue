<script setup lang="ts">
import { computed, watch } from 'vue'
import type { TrainingConfig } from '@/lib/training'
import { Select } from '@/components/design'
import { InputNumber } from '@/components/design'
import { useDatasets } from '@/api/queries'
import { useContextStore } from '@/stores/context'
import { formatInteger, formatNumber } from '@/lib/format'

const config = defineModel<TrainingConfig>({ required: true })
const emit = defineEmits<{ changed: [] }>()
watch(config, () => emit('changed'), { deep: true, flush: 'sync' })
const context = useContextStore()
const datasets = useDatasets()

const selectedDataset = computed(() => datasets.data.value?.find(d => d.manifest_id === context.manifestId))
const budgets = [
  { value: 'quick', label: 'Быстрая проверка', details: '4 096 × 2 окна × 1 запуск' },
  { value: 'standard', label: 'Стандартное', details: '32 768 × 3 окна × 3 запуска' },
  { value: 'deep', label: 'Глубокое', details: '131 072 × 4 окна × 3 запуска' },
] as const
const devices = [{ value:'auto', label:'Автоматически' }, { value:'cuda',label:'GPU (CUDA)' }, { value:'cpu',label:'CPU' }]
const risks = [{ value:'conservative',label:'Осторожный' },{ value:'default',label:'Сбалансированный' },
  { value:'aggressive',label:'Агрессивный' },{ value:'concentrated',label:'Концентрация до 100 %' }]
</script>

<template>
  <div class="training-form">
    <div class="training-section">
      <label for="training-dataset">Данные</label>
      <Select input-id="training-dataset" :model-value="context.manifestId" :options="datasets.data.value ?? []"
        option-label="name" option-value="manifest_id" placeholder="Выберите набор данных" filter
        :loading="datasets.isPending.value" @update:model-value="context.setManifestId($event)" />
      <small v-if="selectedDataset" class="u-muted">{{ selectedDataset.interval_min }} мин · {{ formatInteger(selectedDataset.bar_count) }} свечей · {{ selectedDataset.instruments.length }} инструментов</small>
      <small v-else-if="datasets.isError.value" class="u-muted">Не удалось загрузить наборы данных.</small>
    </div>
    <div class="training-section">
      <strong>HRM-PPO Market Intelligence</strong>

    </div>
    <div class="training-section">
      <label>Длительность обучения</label>
      <div class="training-budgets" role="group" aria-label="Длительность обучения">
        <button v-for="budget in budgets" :key="budget.value" type="button" class="training-choice"
          :aria-pressed="config.budget===budget.value" @click="config.budget=budget.value">
          <strong>{{ budget.label }}</strong>
          <small>{{ budget.details }}</small>
        </button>
      </div>
    </div>
    <div class="training-grid">
      <div class="training-section">
        <label for="training-device">Устройство</label>
        <Select v-model="config.device" input-id="training-device" :options="devices" option-label="label" option-value="value" />
      </div>
      <div class="training-section">
        <label for="training-risk">Риск</label>
        <Select v-model="config.riskProfile" input-id="training-risk" :options="risks" option-label="label" option-value="value" />
      </div>
    </div>
    <p v-if="config.riskProfile==='concentrated'" class="risk-warning">Модель может вложить весь капитал в одну бумагу. Возможны крупные убытки.</p>
    <details class="training-costs">
      <summary>Капитал и издержки <span>{{ formatInteger(config.capital) }} ₽ · {{ formatNumber(config.sellPercent, 4) }} % при продаже</span></summary>
      <div class="training-grid">
        <div class="training-section"><label for="training-capital">Стартовый капитал, ₽</label><InputNumber v-model="config.capital" input-id="training-capital" :min="1" :max-fraction-digits="2" /></div>
        <div class="training-section"><label for="training-buy">Покупка, %</label><InputNumber v-model="config.buyPercent" input-id="training-buy" :min="0" :max="10" :max-fraction-digits="4" /></div>
        <div class="training-section"><label for="training-sell">Продажа, %</label><InputNumber v-model="config.sellPercent" input-id="training-sell" :min="0" :max="10" :max-fraction-digits="4" /></div>
        <div class="training-section"><label for="training-slip">Проскальзывание на сторону, б.п.</label><InputNumber v-model="config.slippageBps" input-id="training-slip" :min="0" :max="1000" :max-fraction-digits="2" /></div>
      </div>
    </details>
  </div>
</template>
<style scoped>
.training-form{display:grid;gap:20px;min-width:0}
.training-section{display:grid;gap:6px;min-width:0}
.training-section label{font-weight:600}
.training-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.training-budgets{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(150px,100%),1fr));gap:8px}
.training-choice{color:inherit;text-align:left;display:grid;gap:6px;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px;cursor:pointer;min-width:0}
.training-choice[aria-pressed=true]{border-color:var(--primary);background:var(--selected)}
.training-choice small{color:var(--muted);line-height:1.4}
.training-costs{border-top:1px solid var(--border);padding-top:12px}
.training-costs summary{cursor:pointer;font-weight:600;margin-bottom:12px;overflow-wrap:anywhere}
.training-costs summary span{font-weight:400;color:var(--muted);margin-left:8px}
.training-form :deep(.el-select),.training-form :deep(.el-input-number),.training-form :deep(.el-input__inner){width:100%;min-width:0}
.risk-warning{color:var(--warning);overflow-wrap:anywhere}
@media(max-width:600px){.training-grid,.training-budgets{grid-template-columns:1fr}.training-choice{display:flex;align-items:center;justify-content:space-between;gap:8px}.training-choice small{text-align:right;max-width:48%}}
</style>
