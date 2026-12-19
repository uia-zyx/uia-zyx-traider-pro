<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Bot, Radar, ChartNoAxesCombined, Newspaper, Swords, Wallet, ShieldCheck, Play, RefreshCw, SlidersHorizontal, ExternalLink, Activity, Clock, ArrowUpRight, CircleStop, MessageSquare, Users, BriefcaseBusiness, History } from 'lucide-vue-next'
import { Button, InputText, InputNumber } from '@/components/design'
import { ElCheckbox, ElProgress, ElTag } from 'element-plus'
import { apiGet, apiPost } from '@/api/client'

interface Config { account:"paper"|"bcs"; monitoring:boolean; paper:boolean; all_market:boolean; tickers:string[]; max_order_rub:number }
interface Agent {id:string;name:string;role:string;description:string}
interface Opinion {ticker:string;action:string;confidence:number;reason:string;event_at:string;evidence:string[];target_weight?:number}
interface Message {agent:string;summary:string;opinions:Opinion[];at:string}
interface Vote {agent:string;action:string|null;confidence:number|null;reason:string}
interface Decision extends Opinion {approved:boolean;consensus_reason?:string;votes?:Vote[];execution:{status:string;reason?:string;order_id?:string}}
interface Result {news:string;sources:{title:string;url:string}[];decisions:Decision[];tickers:string[];total_tickers:number;discussion?:Message[]}
interface Job {job_id:string;status:string;progress:number;stage?:string;message:string;created_at:string;error?:{message?:string};result?:Result|null}
interface Position {ticker:string|null;quantity:number;ai_quantity:number;book_value:string|null;term?:string;weight:number|null;mixed:boolean}
interface Order {order_id:string;ticker:string|null;side:string;quantity:number;filled_quantity:number;price:string;status:string}
interface Fill {fill_id:string;ticker:string|null;side:string;quantity:number;price:string;fee:string;executed_at:string}
interface Portfolio {available:boolean;reason?:string;as_of?:string;cash:string|null;buying_power:string|null;book_equity:string|null;positions:Position[];orders:Order[];fills:Fill[]}
interface State {config:Config;bcs:{configured:boolean;live_trading:boolean};provider:{configured:boolean;model:string;endpoint:string};agents:Agent[];jobs:Job[];latest:Result|null;discussion:Message[];current_job_id:string|null;portfolio:Portfolio}
const state=ref<State|null>(null)
const form=ref<Config>({account:"paper",monitoring:false,paper:false,all_market:true,tickers:[],max_order_rub:25000})
const tickerText=ref(''), busy=ref(false), error=ref(''), initialized=ref(false), confirmed=ref(false)
const settingsOpen=ref(false), selectedAgent=ref('all'), selectedRun=ref(''), rightTab=ref<'positions'|'orders'|'fills'>('positions')
let timer:ReturnType<typeof setInterval>|undefined
const icons=[Radar,ChartNoAxesCombined,Newspaper,Swords,Wallet,ShieldCheck]
const tones=['scout','technical','catalyst','critic','portfolio','risk']
const active=computed(()=>state.value?.jobs.find(j=>j.status==='queued'||j.status==='running'))
const chosenJob=computed(()=>state.value?.jobs.find(j=>j.job_id===selectedRun.value))
const result=computed(()=>selectedRun.value?chosenJob.value?.result??null:state.value?.latest??null)
const messages=computed(()=>selectedRun.value?chosenJob.value?.result?.discussion??[]:state.value?.discussion??[])
const shownMessages=computed(()=>messages.value.filter(m=>selectedAgent.value==='all'||m.agent===selectedAgent.value))
const agentFor=(id:string)=>state.value?.agents.find(a=>a.id===id)
const iconFor=(id:string)=>icons[tones.indexOf(id)]||Bot
const phaseMap:Record<string,string>={news:'scout',technical:'technical',catalyst:'catalyst',critic:'critic',portfolio:'portfolio',risk:'risk'}
const agentStatus=(id:string)=>messages.value.some(m=>m.agent===id)?'Ответил':!selectedRun.value&&active.value?.stage&&phaseMap[active.value.stage]===id?'Работает':'Ожидает'
const actionName=(s:string|null)=>({buy:'Купить',sell:'Продать',hold:'Ждать'}[s??'']||'Нет голоса')
const statusName=(s:string)=>({queued:'В очереди',running:'Выполняется',succeeded:'Готово',failed:'Ошибка',cancelled:'Остановлено',submitted:'Отправлена',filled:'Исполнена',partially_filled:'Частично',blocked:'Отклонено',analysis:'Только анализ',unknown:'Неизвестно',expired:'Истекла',rejected:'Отклонена',validated:'Проверена',new:'Новая'}[s]||s)
const money=(v:string|null|undefined)=>v==null||!Number.isFinite(Number(v))?'—':new Intl.NumberFormat('ru-RU',{style:'currency',currency:'RUB',maximumFractionDigits:2}).format(Number(v))
const percent=(v:number|null|undefined)=>v==null?'—':new Intl.NumberFormat('ru-RU',{style:'percent',maximumFractionDigits:1}).format(v)
const timestamp=(v:string)=>{const d=new Date(v);return Number.isNaN(d.getTime())?'—':d.toLocaleString('ru-RU',{timeZone:'Europe/Moscow',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'})}
const sourceUrl=(s:string)=>/^https?:\/\//i.test(s)?s:undefined
const cashWeight=computed(()=>{const p=state.value?.portfolio;return p?.cash!=null&&Number(p.book_equity)>0?Number(p.cash)/Number(p.book_equity):null})
const isBcs=computed(()=>state.value?.config.account==="bcs")
const mode=computed(()=>isBcs.value?'БКС · анализ':state.value?.config.paper?'Виртуальная торговля':state.value?.config.monitoring?'Автомониторинг':'По запросу')
const priorResults=computed(()=>!selectedRun.value&&state.value?.jobs[0]?.status!=='succeeded'&&result.value)
async function refresh(force=false) {
  try {
    const data=await apiGet<State>('/api/v1/ai/status');state.value=data
    if(!initialized.value||force){form.value={...data.config,all_market:data.config.all_market||(!data.config.tickers.length&&!data.config.monitoring)};tickerText.value=data.config.tickers.join(', ');confirmed.value=data.config.paper;initialized.value=true}
  } catch(e){error.value=e instanceof Error?e.message:'Не удалось получить состояние'}
}
async function save() {
  error.value='';busy.value=true
  try {
    const config={...form.value,tickers:tickerText.value.split(/[\s,;]+/).filter(Boolean).map(s=>s.toUpperCase())}
    if(config.paper&&!confirmed.value)throw Error('Подтвердите автоматические виртуальные заявки')
    await apiPost('/api/v1/ai/settings',config);await refresh(true);settingsOpen.value=false
  } catch(e){error.value=e instanceof Error?e.message:'Не удалось сохранить'}
  finally{busy.value=false}
}
async function scan(){
  busy.value=true;error.value=''
  try{
    // First manual launch with default empty selection explicitly uses the rotating market.
    if(!state.value?.config.all_market&&!state.value?.config.tickers.length){
      await apiPost('/api/v1/ai/settings',{...state.value!.config,all_market:true})
    }
    await apiPost('/api/v1/ai/scan',{});selectedRun.value='';selectedAgent.value='all';await refresh()
  }catch(e){error.value=e instanceof Error?e.message:'Не удалось запустить анализ'}
  finally{busy.value=false}
}
async function switchAccount(account:"paper"|"bcs") {
 if(!state.value||state.value.config.account===account||active.value)return
 busy.value=true;error.value=''
 try {
   await apiPost('/api/v1/ai/settings',{...state.value.config,account,paper:false,monitoring:false})
   selectedRun.value='';selectedAgent.value='all';rightTab.value='positions';await refresh(true)
 }catch(e){error.value=e instanceof Error?e.message:'Не удалось переключить счёт'}
 finally{busy.value=false}
}
async function refreshBcs(){
 busy.value=true;error.value=''
 try{await apiPost('/api/v1/ai/bcs/refresh',{});await refresh()}
 catch(e){error.value=e instanceof Error?e.message:'Не удалось обновить БКС';await refresh()}
 finally{busy.value=false}
}
async function stop() {
  form.value={...state.value!.config,paper:false,monitoring:false};tickerText.value=form.value.tickers.join(', ');confirmed.value=false;await save()
}
function selectRun(id:string){selectedRun.value=id;selectedAgent.value='all'}
onMounted(()=>{void refresh();timer=setInterval(()=>void refresh(),3000)})
onUnmounted(()=>{if(timer)clearInterval(timer)})
</script>
<template>
  <div class="workspace council">
    <header class="council-head">
      <div class="head-title"><div class="head-icon"><Users :size="23"/></div><div><h1>Торговый совет</h1><p class="u-muted">6 AI-агентов · MOEX · {{isBcs?'БКС':'Счёт 1'}}</p></div></div>
      <div class="head-actions">
        <ElTag effect="plain" :type="state?.config.paper?'success':'info'">{{mode}}</ElTag>
        <Button severity="secondary" :disabled="busy" @click="settingsOpen=!settingsOpen"><SlidersHorizontal :size="16"/> Настройки</Button>
        <Button :disabled="busy||!!active||!state?.provider.configured||(isBcs&&!state?.bcs.configured)" @click="scan"><Play :size="16"/> Запустить совет</Button>
        <Button v-if="state?.config.monitoring||state?.config.paper" severity="danger" outlined :disabled="busy" @click="stop"><CircleStop :size="16"/> Стоп</Button>
      </div>
    </header>
    <div v-if="error" class="notice negative" role="alert">{{error}}</div>
    <div v-if="!state" class="pane loading"><Activity :size="20"/> Загрузка состояния…</div>
    <template v-else>
      <div class="account-switch" role="group" aria-label="Счёт для AI-совета">
        <button :disabled="busy||!!active" :aria-pressed="!isBcs" @click="switchAccount('paper')"><Wallet :size="17"/> Счёт 1 <small>Виртуальная торговля</small></button>
        <button :disabled="busy||!!active" :aria-pressed="isBcs" @click="switchAccount('bcs')"><BriefcaseBusiness :size="17"/> БКС <small>Анализ портфеля</small></button>
      </div>
      <div v-if="isBcs" class="notice"><ShieldCheck :size="18"/><div><strong>{{state.portfolio.available?'Портфель БКС получен':'БКС: '+(state.portfolio.reason||'не подключён')}}</strong><p>Только чтение и предложения совета. Реальные сделки не отправляются.</p></div><Button severity="secondary" :disabled="busy||!state.bcs.configured" @click="refreshBcs">Обновить БКС</Button></div>
      <div v-if="!state.provider.configured" class="notice"><Bot :size="18"/><div><strong>Подключите модель</strong><p>Задайте OPENAI_API_KEY на сервере. До подключения совет не выполняет запросы и не создаёт заявки.</p></div></div>
      <section v-if="settingsOpen" class="pane settings">
        <div class="pane-head"><h2><SlidersHorizontal :size="17"/> Настройки совета</h2><span class="u-muted">{{state.provider.model}}</span></div>
        <div class="settings-grid">
          <div class="setting-col">
            <ElCheckbox v-model="form.all_market">Весь рынок (по очереди)</ElCheckbox>
            <label v-if="!form.all_market">Тикеры<InputText v-model="tickerText" placeholder="SBER, GAZP, LKOH"/></label>
            <ElCheckbox v-model="form.monitoring" @change="(on)=>{if(!on){form.paper=false;confirmed=false}}">Мониторинг каждый час</ElCheckbox>
          </div>
          <div v-if="!isBcs" class="setting-col">
            <ElCheckbox v-model="form.paper" :disabled="!form.monitoring">Виртуальные заявки</ElCheckbox>
            <label>Лимит заявки, ₽<InputNumber v-model="form.max_order_rub" :min="1000" :max="100000" :step="1000" :allow-empty="false"/></label>
            <ElCheckbox v-if="form.paper" v-model="confirmed">Подтверждаю виртуальные сделки</ElCheckbox>
          </div>
          <div class="setting-col policy"><strong>Правила исполнения</strong><span>{{isBcs?'Только предложения по сделкам':'3 заявки за цикл · до 6 бумаг'}}</span><span>Риск-менеджер проверяет решения. Заявки исполняются только на виртуальном счёте.</span></div>
        </div>
        <div class="settings-actions"><Button :disabled="busy" @click="save">Сохранить</Button><Button severity="secondary" @click="settingsOpen=false">Закрыть</Button></div>
      </section>
      <div class="council-metrics">
        <div class="metric"><span><Wallet :size="15"/> {{isBcs?'Капитал':'Капитал по учёту'}}</span><strong>{{money(state.portfolio.book_equity)}}</strong><small>{{isBcs?'Общий капитал не получен':'Без рыночной переоценки'}}</small></div>
        <div class="metric"><span><BriefcaseBusiness :size="15"/> Доступно для покупок</span><strong>{{money(state.portfolio.buying_power)}}</strong><small>{{isBcs?'Лимиты не получены':'С учётом резервов'}}</small></div>
        <div class="metric"><span><Activity :size="15"/> Позиции</span><strong>{{state.portfolio.positions.length}}</strong><small>{{isBcs?'Из портфеля БКС':'На виртуальном счёте'}}</small></div>
        <div class="metric"><span><Users :size="15"/> Совет</span><strong>{{messages.length}} / 6</strong><small>{{active?.message||(messages.length?'Цикл завершён':'Ожидает запуска')}}</small></div>
      </div>
      <div class="council-grid">
        <aside class="pane team">
          <div class="pane-head"><h2>Команда</h2><button class="text-btn" @click="selectedAgent='all'">Все</button></div>
          <button v-for="a in state.agents" :key="a.id" :class="['agent-card',{chosen:selectedAgent===a.id}]" @click="selectedAgent=selectedAgent===a.id?'all':a.id" :aria-pressed="selectedAgent===a.id" :title="a.description">
            <span :class="['avatar',a.id]"><component :is="iconFor(a.id)" :size="23"/></span>
            <span class="agent-text"><strong>{{a.name}}</strong><span>{{a.role}}</span><span :class="['agent-status',{'speaking':agentStatus(a.id)==='Работает','done':agentStatus(a.id)==='Ответил'}]"><i/>{{agentStatus(a.id)}}</span></span>
          </button>
          <div class="team-foot"><ShieldCheck :size="16"/> {{isBcs?'БКС — только анализ':'Решения выполняются только на Счёте 1'}}</div>
        </aside>
        <section class="pane discussion" aria-label="Дискуссия агентов">
          <div class="pane-head"><h2><MessageSquare :size="18"/> Дискуссия</h2><span class="u-muted">{{selectedRun?'Архив':active?'В процессе':'Текущий цикл'}}</span></div>
          <div v-if="!selectedRun&&active" class="progress"><div><strong>{{active.message||'Запуск'}}</strong><span>{{Math.round(active.progress*100)}}%</span></div><ElProgress :percentage="Math.round(active.progress*100)" :show-text="false"/></div>
          <div v-if="selectedRun" class="archive-note"><Clock :size="15"/> {{timestamp(chosenJob?.created_at||'')}} <button class="text-btn" @click="selectRun('')">К текущему</button></div>
          <div v-if="!shownMessages.length" class="quiet">
            <div class="quiet-icon"><MessageSquare :size="30"/></div>
            <h3>{{selectedAgent==='all'?'Совет ещё не высказался':'Нет сообщений агента'}}</h3>
            <p>{{active?'Сообщения появятся после завершения вызова модели.':'Запустите анализ. Здесь появятся обоснования, контраргументы и решения команды.'}}</p>
            <Button v-if="selectedAgent!=='all'" severity="secondary" @click="selectedAgent='all'">Все агенты</Button>
          </div>
          <article v-for="(m,i) in shownMessages" :key="m.agent+i" class="message">
            <div :class="['avatar small',m.agent]"><component :is="iconFor(m.agent)" :size="18"/></div>
            <div class="message-body">
              <div class="message-head"><strong>{{agentFor(m.agent)?.name||m.agent}}</strong><span>{{agentFor(m.agent)?.role}}</span><time>{{timestamp(m.at)}}</time></div>
              <p class="message-summary">{{m.summary}}</p>
              <div v-for="o in m.opinions" :key="o.ticker" class="opinion">
                <div class="opinion-head"><strong>{{o.ticker}}</strong><span :class="['signal',o.action]">{{actionName(o.action)}}</span><span class="u-muted">{{percent(o.confidence)}} уверенность</span><span v-if="o.target_weight!==undefined" class="u-muted">Цель {{percent(o.target_weight)}}</span></div>
                <p>{{o.reason}}</p>
              </div>
            </div>
          </article>
          <div v-if="result?.sources?.length" class="sources"><strong>Источники</strong><a v-for="s in result.sources" :key="s.url" :href="sourceUrl(s.url)" target="_blank" rel="noopener noreferrer">{{s.title||s.url}} <ExternalLink :size="13"/></a></div>
        </section>
        <aside class="right-stack">
          <section class="pane decisions">
            <div class="pane-head"><h2><ShieldCheck :size="17"/> Решения</h2><span v-if="priorResults" class="u-muted">Предыдущий цикл</span></div>
            <div v-if="!result?.decisions?.length" class="side-empty">Нет согласованных решений</div>
            <article v-for="d in result?.decisions||[]" :key="d.ticker" class="decision">
              <div class="decision-title"><strong>{{d.ticker}}</strong><span :class="['signal',d.action]">{{actionName(d.action)}}</span></div>
              <div v-if="d.target_weight!==undefined" class="weight-line"><span>Целевая доля</span><strong>{{percent(d.target_weight)}}</strong></div>
              <ElProgress v-if="d.target_weight!==undefined" :percentage="d.target_weight*100" :show-text="false"/>
              <div v-if="d.votes?.length" class="votes" aria-label="Голоса агентов"><span v-for="v in d.votes" :key="v.agent" :class="['vote',v.action||'hold']" :title="(agentFor(v.agent)?.name||v.agent)+': '+actionName(v.action)+' — '+v.reason"><component :is="iconFor(v.agent)" :size="13"/>{{v.action==='buy'?'↑':v.action==='sell'?'↓':'—'}}</span></div>
              <p>{{d.consensus_reason||d.reason}}</p><div :class="['decision-state',{'allowed':d.approved}]">{{statusName(d.execution.status)}} · {{d.execution.reason||'Проверено OMS'}}</div>
              <details v-if="d.votes?.length"><summary>Аргументы голосов</summary><p v-for="v in d.votes" :key="v.agent"><strong>{{agentFor(v.agent)?.name}} · {{actionName(v.action)}}</strong> — {{v.reason}}</p></details>
            </article>
          </section>
          <section class="pane portfolio">
            <div class="pane-head"><h2><Wallet :size="17"/> Портфель</h2><RouterLink :to="{name:'accounts'}" class="text-btn" title="Открыть счёт"><ArrowUpRight :size="17"/></RouterLink></div>
            <div v-if="!isBcs" class="weight-line"><span>Деньги</span><strong>{{percent(cashWeight)}}</strong></div>
            <ElProgress v-if="cashWeight!==null" :percentage="Math.min(100,Math.max(0,cashWeight*100))" :show-text="false"/>
            <div class="portfolio-tabs"><button v-for="t in (isBcs?[{id:'positions',label:'Позиции'}]:[{id:'positions',label:'Позиции'},{id:'orders',label:'Заявки'},{id:'fills',label:'Сделки'}]) as {id:'positions'|'orders'|'fills';label:string}[]" :key="t.id" :aria-pressed="rightTab===t.id" @click="rightTab=t.id">{{t.label}}</button></div>
            <template v-if="rightTab==='positions'">
              <div v-if="!state.portfolio.positions.length" class="side-empty">{{state.portfolio.available?'Открытых позиций нет':'Портфель недоступен'}}</div>
              <div v-for="(p,i) in state.portfolio.positions" :key="i" class="portfolio-row"><div><strong>{{p.ticker||'—'}}</strong><small>{{p.quantity}} шт. · {{isBcs?p.term||'БКС':p.mixed?'Ручные/смешанные':'AI: '+p.ai_quantity+' шт.'}}</small></div><div class="end"><strong>{{percent(p.weight)}}</strong><small>{{money(p.book_value)}}</small></div></div>
            </template>
            <template v-else-if="rightTab==='orders'">
              <div v-if="!state.portfolio.orders.length" class="side-empty">Заявок AI нет</div>
              <div v-for="o in state.portfolio.orders" :key="o.order_id" class="portfolio-row"><div><strong>{{o.ticker||'—'}} · {{actionName(o.side)}}</strong><small>{{o.filled_quantity}} / {{o.quantity}} шт.</small></div><div class="end"><strong>{{money(o.price)}}</strong><small>{{statusName(o.status)}}</small></div></div>
            </template>
            <template v-else>
              <div v-if="!state.portfolio.fills.length" class="side-empty">Исполненных сделок AI нет</div>
              <div v-for="f in state.portfolio.fills" :key="f.fill_id" class="portfolio-row"><div><strong>{{f.ticker||'—'}} · {{actionName(f.side)}}</strong><small>{{f.quantity}} шт. · {{timestamp(f.executed_at)}}</small></div><div class="end"><strong>{{money(f.price)}}</strong><small>Комиссия {{money(f.fee)}}</small></div></div>
            </template>
          </section>
        </aside>
      </div>
      <section class="pane history">
        <div class="pane-head"><h2><History :size="17"/> Заседания</h2><Button severity="secondary" size="small" @click="refresh()"><RefreshCw :size="14"/> Обновить</Button></div>
        <div v-if="!state.jobs.length" class="side-empty">История пуста</div>
        <div v-for="job in state.jobs" :key="job.job_id" class="history-row">
          <span>{{timestamp(job.created_at)}}</span><strong>{{statusName(job.status)}}</strong><span>{{job.error?.message||job.message}}</span>
          <button v-if="job.result" class="text-btn" @click="selectRun(job.job_id)">Открыть дискуссию</button><RouterLink v-else :to="{name:'jobs',query:{job:job.job_id}}">Журнал</RouterLink>
        </div>
      </section>
    </template>
  </div>
</template>
<style scoped>
.account-switch{display:flex;gap:6px;flex-wrap:wrap}.account-switch button{display:flex;align-items:center;gap:8px;flex:1;min-width:135px;padding:10px 12px;color:var(--text);background:var(--surface);border:1px solid var(--border);border-radius:8px;cursor:pointer}.account-switch button[aria-pressed=true]{color:var(--primary);background:var(--selected);border-color:var(--primary)}.account-switch small{color:var(--muted);margin-left:auto;font-size:11px}.notice>div{flex:1;min-width:0}.council{max-width:1800px;margin:0 auto;width:100%;gap:16px}
.council-head,.head-title,.head-actions,.pane-head,.metric span,.message-head,.opinion-head,.decision-title,.weight-line,.settings-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.council-head,.pane-head,.decision-title,.weight-line{justify-content:space-between}
.head-title{gap:12px}.head-title h1{font-size:25px;margin:0 0 3px}.head-title p{margin:0}
.head-icon{display:grid;place-items:center;width:44px;height:44px;border-radius:12px;background:var(--selected);color:var(--primary)}
.head-actions{gap:8px}.pane{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:16px;min-width:0}
.pane-head{min-height:25px;margin-bottom:12px}.pane-head h2{display:flex;align-items:center;gap:7px;margin:0;font-size:15px}
.notice{display:flex;align-items:center;gap:10px;padding:12px 14px;border:1px solid var(--border);border-radius:var(--radius-lg);background:var(--raised);color:var(--text)}
.notice p{color:var(--muted);font-size:12px;margin:3px 0 0}.notice.negative{color:var(--negative)}
.settings-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}.setting-col{display:grid;align-content:start;gap:8px;min-width:0}.setting-col label:not(.el-checkbox){display:grid;gap:4px}.policy{color:var(--muted);font-size:12px}.policy strong{color:var(--text)}.settings-actions{margin-top:12px}.setting-col :deep(.el-checkbox){white-space:normal;height:auto;min-height:28px;max-width:100%}.setting-col :deep(.el-checkbox__label){white-space:normal}
.council-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);overflow:hidden}
.metric{min-width:0;padding:14px 16px;display:grid;gap:5px;border-right:1px solid var(--border)}.metric:last-child{border:0}.metric span{color:var(--muted);font-size:12px}.metric strong{font-size:21px;letter-spacing:-.4px;font-variant-numeric:tabular-nums}.metric small{color:var(--muted);font-size:11px;overflow-wrap:anywhere}
.council-grid{display:grid;grid-template-columns:minmax(205px,.84fr) minmax(320px,2fr) minmax(250px,1fr);gap:12px;align-items:start}
.team{padding:12px;display:grid;gap:3px;position:sticky;top:0}.team .pane-head{margin:0 4px 6px}
.agent-card{display:flex;text-align:left;gap:10px;background:transparent;color:var(--text);border:1px solid transparent;border-radius:var(--radius-md);padding:6px 8px;cursor:pointer;width:100%;min-width:0}
.agent-card:hover{background:var(--hover)}.agent-card.chosen{background:var(--selected);border-color:var(--primary)}
.avatar{width:43px;height:43px;flex:0 0 43px;display:grid;place-items:center;border-radius:13px;border:1px solid color-mix(in srgb,var(--agent-color) 45%,var(--border));color:var(--agent-color);background:color-mix(in srgb,var(--agent-color) 13%,var(--surface))}
.avatar.scout{--agent-color:var(--primary)}.avatar.technical{--agent-color:var(--positive)}.avatar.catalyst{--agent-color:var(--research)}.avatar.critic{--agent-color:var(--warning)}.avatar.portfolio{--agent-color:var(--primary)}.avatar.risk{--agent-color:var(--negative)}.avatar.small{width:34px;height:34px;flex-basis:34px;border-radius:10px}
.agent-text{display:grid;gap:2px;min-width:0}.agent-text strong{font-size:14px}.agent-text>span{font-size:12px}.agent-text small{color:var(--muted);font-size:11px;line-height:1.35}.agent-status{display:flex;align-items:center;gap:5px;color:var(--muted);font-size:10px!important;margin-top:3px}.agent-status i{width:6px;height:6px;border-radius:50%;background:var(--muted)}.agent-status.speaking{color:var(--primary)}.agent-status.speaking i{background:var(--primary)}.agent-status.done{color:var(--positive)}.agent-status.done i{background:var(--positive)}
.team-foot{display:flex;gap:7px;color:var(--muted);font-size:11px;border-top:1px solid var(--border);padding:12px 5px 0;margin-top:6px}
.text-btn{color:var(--primary);background:transparent;border:0;padding:2px;cursor:pointer;font-size:12px;text-align:right}
.discussion{min-height:465px}.discussion .pane-head{padding-bottom:10px;border-bottom:1px solid var(--border)}
.progress{background:var(--raised);border-radius:var(--radius-md);padding:10px;margin-bottom:14px}.progress>div:first-child{display:flex;justify-content:space-between;margin-bottom:7px;font-size:12px}
.quiet{min-height:365px;display:grid;align-content:center;justify-items:center;gap:10px;text-align:center;padding:24px;color:var(--muted)}.quiet-icon{display:grid;place-items:center;width:64px;height:64px;border:1px solid var(--border);border-radius:18px;background:var(--raised);color:var(--primary)}.quiet h3{color:var(--text);font-size:15px}.quiet p{font-size:12px;max-width:300px;line-height:1.65}
.message{display:flex;gap:10px;padding:13px 0;border-bottom:1px solid var(--border)}.message:last-child{border-bottom:0}.message-body{min-width:0;flex:1}.message-head{font-size:12px;gap:6px}.message-head strong{font-size:13px}.message-head span,.message-head time{font-size:11px;color:var(--muted)}.message-head time{margin-left:auto}.message-summary{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.6;margin:8px 0;font-size:13px}
.opinion{border:1px solid var(--border);border-radius:var(--radius-sm);padding:9px;margin:7px 0 0;background:var(--canvas)}.opinion-head{font-size:11px}.opinion-head strong{font-size:12px}.opinion p,.decision p{font-size:12px;line-height:1.5;margin:6px 0;overflow-wrap:anywhere}.signal{font-size:11px;padding:2px 6px;border-radius:4px;background:var(--raised);color:var(--muted);font-weight:600}.signal.buy,.vote.buy{background:var(--positive-soft);color:var(--positive)}.signal.sell,.vote.sell{background:var(--negative-soft);color:var(--negative)}
.sources{display:grid;gap:7px;font-size:12px;margin-top:14px}.sources a{overflow-wrap:anywhere;display:flex;align-items:center;gap:5px}.archive-note{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:12px}.archive-note button{margin-left:auto}
.right-stack{display:grid;gap:12px;min-width:0}.decision{border-top:1px solid var(--border);padding:12px 0}.decision:last-child{padding-bottom:0}.decision-title strong{font-size:15px}.weight-line{font-size:12px;margin:8px 0;color:var(--muted)}.weight-line strong{color:var(--text)}.votes{display:flex;gap:5px;flex-wrap:wrap;margin-top:9px}.vote{display:flex;gap:2px;align-items:center;padding:3px 5px;border-radius:4px;background:var(--raised);color:var(--muted);font-size:11px}.decision-state{font-size:11px;color:var(--warning);overflow-wrap:anywhere}.decision-state.allowed{color:var(--positive)}.decision details{font-size:11px;margin-top:7px;color:var(--muted)}.decision summary{cursor:pointer}
.portfolio-tabs{display:flex;gap:4px;border-bottom:1px solid var(--border);margin-top:14px}.portfolio-tabs button{border:0;background:transparent;color:var(--muted);font-size:11px;padding:7px 6px;cursor:pointer;white-space:nowrap}.portfolio-tabs button[aria-pressed=true]{color:var(--primary);border-bottom:2px solid var(--primary)}
.portfolio-row{display:flex;justify-content:space-between;gap:8px;padding:10px 0;border-bottom:1px solid var(--border);font-size:12px}.portfolio-row:last-child{border:0}.portfolio-row>div{display:grid;gap:3px;min-width:0}.portfolio-row small{color:var(--muted);font-size:10px;overflow-wrap:anywhere}.end{text-align:right}
.side-empty{color:var(--muted);font-size:12px;padding:14px 0}.history-row{display:grid;grid-template-columns:100px 100px minmax(0,1fr) auto;gap:10px;align-items:center;padding:10px 0;border-bottom:1px solid var(--border);font-size:12px}.history-row:last-child{border:0}.history-row span{color:var(--muted);overflow-wrap:anywhere}.loading{display:flex;gap:10px;align-items:center}
@media(max-width:1250px){.council-grid{grid-template-columns:minmax(180px,.8fr) minmax(280px,1.6fr)}.right-stack{grid-column:1/-1;grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:760px){.council{gap:12px}.council-grid{grid-template-columns:minmax(0,1fr)}.team{position:static;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px}.team .pane-head,.team-foot{grid-column:1/-1}.agent-card{padding:8px 5px;gap:6px}.avatar{width:33px;height:33px;flex-basis:33px;border-radius:9px}.agent-text small{display:none}.council-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.metric{padding:10px;border-bottom:1px solid var(--border)}.metric:nth-child(even){border-right:0}.metric strong{font-size:17px}.right-stack{grid-column:auto;grid-template-columns:1fr}.discussion{min-height:320px}.quiet{min-height:230px;padding:14px}.settings-grid{grid-template-columns:1fr}.head-title h1{font-size:21px}.head-actions{width:100%}.head-actions :deep(.el-button){flex:1}.history-row{grid-template-columns:1fr 1fr}.history-row span:nth-child(3){grid-column:1/-1}.pane{padding:12px}}
</style>
