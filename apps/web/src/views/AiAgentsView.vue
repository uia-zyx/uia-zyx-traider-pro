<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Bot, Newspaper, ShieldCheck, ScanSearch, CirclePlay, RefreshCw, ExternalLink } from 'lucide-vue-next'
import { Button, InputText, InputNumber } from '@/components/design'
import { ElCheckbox } from 'element-plus'
import { apiGet, apiPost } from '@/api/client'

interface Config { monitoring: boolean; paper: boolean; all_market: boolean; tickers: string[]; max_order_rub: number }
interface Decision { ticker: string; action: string; confidence: number; reason: string; event_at: string; approved: boolean; evidence: string[]; execution: {status: string; reason?: string; order_id?: string} }
interface Result { news: string; sources: {title: string;url:string}[]; decisions: Decision[]; tickers: string[]; total_tickers: number; fills: {order_id:string;quantity:number;status:string}[] }
interface Job {job_id:string;status:string;progress:number;message:string;created_at:string;error?: {message?:string}}
interface State { config:Config; provider:{configured:boolean;model:string;endpoint:string}; agents:{name:string;role:string}[]; jobs:Job[];latest:Result|null }
const state=ref<State|null>(null)
const form=ref<Config>({monitoring:false,paper:false,all_market:false,tickers:[],max_order_rub:25000})
const tickerText=ref('')
const busy=ref(false)
const error=ref('')
const initialized=ref(false)
const confirmed=ref(false)
let timer: ReturnType<typeof setInterval> | undefined
const active=computed(()=>state.value?.jobs.find(j=>j.status==='queued'||j.status==='running'))
const actionName=(s:string)=>({buy:'Купить',sell:'Продать',hold:'Наблюдать'}[s]||s)
const statusName=(s:string)=>({queued:'В очереди',running:'Выполняется',succeeded:'Готово',failed:'Ошибка',cancelled:'Остановлено',submitted:'Заявка отправлена',filled:'Исполнено',partially_filled:'Частично исполнено',blocked:'Заблокировано',analysis:'Анализ',unknown:'Неизвестно',expired:'Истекла',rejected:'Отклонена',validated:'Проверена'}[s]||s)
const sourceUrl=(s:string)=>/^https?:\/\//i.test(s)?s:undefined
async function refresh(force=false) {
  try {
    const data=await apiGet<State>('/api/v1/ai/status')
    state.value=data
    if (!initialized.value||force) {
      form.value={...data.config};tickerText.value=data.config.tickers.join(', ')
      confirmed.value=data.config.paper;initialized.value=true
    }
  } catch(e) { error.value=e instanceof Error?e.message:'Не удалось получить состояние' }
}
async function save() {
  error.value='';busy.value=true
  try {
    const config={...form.value,tickers:tickerText.value.split(/[\s,;]+/).filter(Boolean).map(s=>s.toUpperCase())}
    if (config.paper&&!confirmed.value) throw Error('Подтвердите автоматические виртуальные заявки')
    await apiPost('/api/v1/ai/settings',config)
    await refresh(true)
  } catch(e) {error.value=e instanceof Error?e.message:'Не удалось сохранить'}
  finally {busy.value=false}
}
async function scan(){
  busy.value=true;error.value=''
  try {await apiPost('/api/v1/ai/scan',{});await refresh()}
  catch(e){error.value=e instanceof Error?e.message:'Не удалось запустить анализ'}
  finally{busy.value=false}
}
async function stop() {
  form.value.paper=false;form.value.monitoring=false;confirmed.value=false
  await save()
}
onMounted(()=>{void refresh();timer=setInterval(()=>void refresh(),5000)})
onUnmounted(()=>{if(timer)clearInterval(timer)})
</script>
<template>
  <div class="ai-page">
    <header class="ai-head">
      <div><h1>AI-агенты</h1><p class="u-muted">Новости MOEX, оценка событий и виртуальная торговля</p></div>
      <Button severity="secondary" :disabled="busy" @click="refresh()"><RefreshCw :size="16"/> Обновить</Button>
    </header>
    <div v-if="error" class="ai-error" role="alert">{{ error }}</div>
    <div v-if="!state" class="ai-panel u-muted">Загрузка состояния…</div>
    <template v-else>
      <div class="ai-summary">
        <div class="ai-panel"><span class="u-muted">Подключение</span><strong>{{state.provider.configured?'API-ключ настроен':'API-ключ не задан'}}</strong><small>{{state.provider.model}}</small></div>
        <div class="ai-panel"><span class="u-muted">Мониторинг</span><strong>{{state.config.monitoring?'Каждый час':'По запросу'}}</strong><small>Пакеты по 6 бумаг</small></div>
        <div class="ai-panel"><span class="u-muted">Торговля</span><strong>{{state.config.paper?'Виртуальная':'Только анализ'}}</strong><small>Реальный счёт недоступен</small></div>
      </div>
      <div v-if="!state.provider.configured" class="ai-panel">
        <h2>Подключение LLM</h2>
        <p>Задайте на сервере <code>OPENAI_API_KEY</code>. Для совместимого Responses API используйте <code>TRAIDER_AI_BASE_URL</code> и <code>TRAIDER_AI_MODEL</code>. Ключ не передаётся в браузер.</p>
      </div>
      <div class="ai-layout">
        <section class="ai-panel">
          <h2><ScanSearch :size="18"/> Настройки наблюдения</h2>
          <ElCheckbox v-model="form.all_market">Весь рынок (по очереди)</ElCheckbox>
          <label v-if="!form.all_market" class="ai-field">Тикеры <InputText v-model="tickerText" placeholder="SBER, GAZP, LKOH"/></label>
          <ElCheckbox v-model="form.monitoring" @change="(on) => {if (!on) {form.paper=false; confirmed=false}}">Мониторинг каждый час</ElCheckbox>
          <ElCheckbox v-model="form.paper" :disabled="!form.monitoring">Виртуальные заявки</ElCheckbox>
          <template v-if="form.paper">
            <label class="ai-field">Лимит одной заявки, ₽ <InputNumber v-model="form.max_order_rub" :min="1000" :max="100000" :step="1000" :allow-empty="false"/></label>
            <ElCheckbox v-model="confirmed">Подтверждаю виртуальные заявки на Счёте 1</ElCheckbox>
          </template>
          <div class="ai-actions">
            <Button :disabled="busy" @click="save">Сохранить</Button>
            <Button severity="secondary" :disabled="busy||!!active||!state.provider.configured" @click="scan"><CirclePlay :size="16"/> Анализ</Button>
            <Button v-if="state.config.monitoring||state.config.paper" severity="danger" outlined :disabled="busy" @click="stop">Остановить</Button>
          </div>
        </section>
        <section class="ai-panel">
          <h2><Bot :size="18"/> Команда</h2>
          <div v-for="(agent,i) in state.agents" :key="agent.name" class="ai-agent">
            <component :is="[Newspaper,ScanSearch,ShieldCheck,Bot][i]||Bot" :size="20"/>
            <div><strong>{{agent.name}}</strong><p class="u-muted">{{agent.role}}</p></div>
          </div>
        </section>
      </div>
      <section v-if="active" class="ai-panel"><h2>Выполняется анализ</h2><progress :value="active.progress" max="1"/><p>{{active.message||statusName(active.status)}}</p></section>
      <section class="ai-panel">
        <h2><Newspaper :size="18"/> Новости и решения</h2>
        <template v-if="state.latest">
          <p class="u-muted">Проверено: {{state.latest.tickers.join(', ')}} · {{state.latest.total_tickers}} в наблюдении</p>
          <div class="ai-decisions">
            <article v-for="d in state.latest.decisions" :key="d.ticker" class="ai-decision">
              <div class="ai-decision-head"><strong>{{d.ticker}}</strong><span :class="['ai-signal',d.action]">{{actionName(d.action)}}</span><span class="u-muted">{{Math.round(d.confidence*100)}}% уверенность модели</span></div>
              <p>{{d.reason}}</p><small>{{statusName(d.execution.status)}} · {{d.execution.reason||d.execution.order_id}}</small>
              <div class="ai-links"><a v-for="url in d.evidence" :key="url" :href="sourceUrl(url)" target="_blank" rel="noopener noreferrer"><ExternalLink :size="12"/> Источник</a></div>
            </article>
          </div>
          <details open><summary>Новостная сводка и источники ({{state.latest.sources.length}})</summary><p class="ai-news">{{state.latest.news}}</p>
            <a v-for="s in state.latest.sources" :key="s.url" class="ai-source" :href="sourceUrl(s.url)" target="_blank" rel="noopener noreferrer">{{s.title||s.url}} <ExternalLink :size="13"/></a>
          </details>
        </template>
        <p v-else class="u-muted">Пока нет завершённого анализа. Настройте наблюдение и запустите команду.</p>
      </section>
      <section class="ai-panel">
        <h2>Последние запуски</h2>
        <p v-if="!state.jobs.length" class="u-muted">Нет запусков</p>
        <div v-for="job in state.jobs" :key="job.job_id" class="ai-job"><span>{{statusName(job.status)}}</span><span class="u-muted">{{job.created_at}}</span><span>{{job.error?.message||job.message}}</span><RouterLink :to="{name:'jobs',query:{job:job.job_id}}">Журнал</RouterLink></div>
      </section>
    </template>
  </div>
</template>
<style scoped>
.ai-page{display:grid;gap:14px;max-width:1600px;margin:0 auto;padding:10px 0 24px}
.ai-head,.ai-actions,.ai-decision-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.ai-head{justify-content:space-between}.ai-head h1{margin:0 0 4px;font-size:1.55rem}.ai-head p{margin:0}
.ai-panel{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:16px;min-width:0}
.ai-panel h2{display:flex;align-items:center;gap:8px;font-size:1rem;margin:0 0 14px}
.ai-summary{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.ai-summary .ai-panel{display:grid;gap:6px}.ai-summary strong{font-size:1.18rem}.ai-summary small{color:var(--muted)}
.ai-layout{display:grid;grid-template-columns:1.25fr 1fr;gap:12px}
.ai-field,.ai-check{display:flex;gap:9px;margin:12px 0;align-items:center}
.ai-field{flex-direction:column;align-items:stretch}
.ai-field input{border:1px solid var(--border);background:var(--canvas);color:var(--text);border-radius:8px;padding:10px;min-width:0}
.ai-panel :deep(.el-checkbox){display:flex;height:auto;min-height:32px;max-width:100%;margin-right:0;white-space:normal}.ai-panel :deep(.el-checkbox__label){white-space:normal;overflow-wrap:anywhere}
.ai-btn{display:inline-flex;align-items:center;gap:6px;min-height:40px;padding:8px 13px;border-radius:9px;border:1px solid var(--border);background:var(--surface);color:var(--text);cursor:pointer}
.ai-btn:disabled{opacity:.45;cursor:not-allowed}.ai-primary{background:var(--selected);color:var(--primary)}.ai-stop{color:var(--negative)}
.ai-agent{display:flex;gap:12px;align-items:center;padding:11px 0;border-bottom:1px solid var(--border)}.ai-agent:last-child{border:0}.ai-agent p{margin:3px 0 0;font-size:.85rem}
.ai-decision{border:1px solid var(--border);padding:12px;border-radius:9px}.ai-decisions{display:grid;gap:9px;margin:12px 0}
.ai-signal{font-weight:600}.ai-signal.buy{color:var(--positive)}.ai-signal.sell{color:var(--negative)}
.ai-links,.ai-source{display:flex;gap:7px;align-items:center;flex-wrap:wrap}.ai-source{margin:8px 0}.ai-links a{display:inline-flex;align-items:center;gap:4px}
.ai-news{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}.ai-job{display:flex;flex-wrap:wrap;gap:12px;border-top:1px solid var(--border);padding:10px 0}
.ai-error{color:var(--negative);border:1px solid var(--negative);border-radius:9px;padding:10px}.ai-panel progress{width:100%;accent-color:var(--primary)}
@media(max-width:700px){.ai-layout,.ai-summary{grid-template-columns:1fr}.ai-panel{padding:12px}.ai-head{align-items:flex-start}}
</style>
