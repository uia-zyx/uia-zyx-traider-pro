<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import { Button } from '@/components/design'
import { MultiSelect } from '@/components/design'
import {apiGet,ApiError} from '@/api/client'
import {formatNumber} from '@/lib/format'
const props=defineProps<{manifest:string|null, selected:string|null, items:{instrument_id:string,symbol:string}[]}>()
type Row={days:number,trades:number,wins:number,concentrated:number,costs:number,net:number,pct:number,drawdown:number,exits:Record<string,number>}
type Report={train_days:number,start:string,end:string,count:number,rows:Row[]}
const ids=ref<string[]>([])
const engines=['PPO','A2C','SAC','TD3','DQN','Momentum','MeanReversion','Ridge','ElasticNet','Huber','Quantile','LightGBM','RandomForest','ExtraTrees','HistGradientBoosting']
const engine=ref('rules')
const extended=ref(false)
const learned=computed(()=>engine.value!=='rules')
const notes:Record<string,string>={
 CatBoostMean:'Усредняет оценки пяти запусков CatBoost. Обучение займёт больше времени.',
 CatBoostConsensus:'Вычитает из средней оценки разброс пяти прогнозов. При разногласиях входов может стать меньше.',
 PPO:'Управляет размером и порогом входа. Для самостоятельного выбора акций откройте Лабораторию.',
 SAC:'Плавно меняет долю капитала с учётом риска потери.',
 TD3:'Меняет долю капитала и ужесточает критерий входа.',
 A2C:'Выбирает 20%, 60% или 100% допустимой позиции.',
 DQN:'Выбирает пропуск, четверть, половину или полную позицию.',
}

const minutes=ref(30),target=ref(.5),stop=ref(.4),commission=ref(.03),slip=ref(.02)
const pending=ref(false),error=ref(''),result=ref<Report|null>(null)
watch(()=>[props.manifest,props.selected],()=>{ids.value=props.selected?[props.selected]:[]},{immediate:true})
const url=computed(()=>{
 const q=new URLSearchParams({strategy:engine.value})
 if(learned.value && extended.value)q.set('extended','true')
 for(const id of ids.value)q.append('instrument_id',id)
 for(const [key,value] of Object.entries({minutes:minutes.value,target:target.value,stop:stop.value,commission:commission.value,slip:slip.value}))q.set(key,String(value))
 return '/api/datasets/'+encodeURIComponent(props.manifest??'')+'/intraday?'+q
})
watch(url,()=>{result.value=null;error.value=''})
async function run(){
 if(pending.value)return
 const path=url.value
 pending.value=true;error.value='';result.value=null
 try{
  const response=await apiGet<Report>(path,{retries:1})
  if(path===url.value)result.value=response
 }catch(e){if(path===url.value)error.value=e instanceof ApiError?e.displayMessage:'Не удалось получить отчёт'}
 finally{pending.value=false}
}
</script>
<template>
 <details class="study">
  <summary>Проверить внутридневную стратегию <span>5 минут — 6 часов</span></summary>
  <p>Симуляция · 1 млн ₽ · Свечи 5 мин · 10–18 МСК</p>
  <form @submit.prevent="run">
   <label class="engine">Метод
    <select v-model="engine" aria-label="Источник сигнала">
      <option value="rules">Пять условий</option>
      <option value="CatBoost">CatBoost · итог сделки</option>
      <option value="CatBoostMean">CatBoost · среднее пяти моделей</option>
      <option value="CatBoostConsensus">CatBoost · с поправкой на разброс</option>
      <optgroup label="Оценка выхода и управление позицией">
        <option v-for="name in engines" :key="name" :value="name">{{ 'CatBoost + ' + name }}</option>
      </optgroup>
    </select>
   </label>
   <label class="universe">Бумаги · {{ ids.length }} из 30
    <MultiSelect v-model="ids" :options="items" filter option-label="symbol" option-value="instrument_id" :selection-limit="30" :max-selected-labels="2" selected-items-label="Выбрано {0}" placeholder="Выберите бумаги" aria-label="Бумаги для проверки"/>
   </label>
   <label>Удержание, мин<input v-model.number="minutes" type="number" min="5" max="360" step="5" required></label>
   <label>Цель, %<input v-model.number="target" type="number" min="0.5" max="5" step="0.05" required></label>
   <details class="fees"><summary>Параметры</summary>
   <label v-if="learned">Индикаторы
    <select v-model="extended"><option :value="false">Базовые · 10</option><option :value="true">Расширенные · 17</option></select>
   </label>
   <label>Стоп, %<input v-model.number="stop" type="number" min="0.05" max="5" step="0.05" required></label>
   <label>Продажа, %<input v-model.number="commission" type="number" min="0" max="1" step="0.001" required></label>
   <label>Проскальзывание, %<input v-model.number="slip" type="number" min="0" max="1" step="0.001" required></label>
   </details>
   <Button label="Сравнить" type="submit" size="small" :loading="pending" :disabled="!manifest||!ids.length||pending"/>
  </form>
  <p v-if="learned">{{ notes[engine] || 'Оценка чистого результата выхода.' }} Минимум 20 сессий, первые две трети для обучения.</p>
  <p v-if="learned && extended">Добавлены тени свечи, отрыв от минимума, гэп, RSI и два признака истинного диапазона. Расчёт с начала сессии по закрытым свечам.</p>
  <details class="rules"><summary>Как ограничен риск</summary>
   <p>До четырёх позиций по 25% капитала на начало дня. Единственный лидер с максимальной оценкой может занять до 100% свободного портфеля, если открытых позиций нет. Это повышает риск. При касании стопа и цели в одной свече первым считается стоп. При снижении капитала на 2% новые входы блокируются до следующего дня.</p>
  </details>
  <p v-if="error" role="alert">{{ error }}</p>
  <template v-if="result">
   <p>{{ result.start }} — {{ result.end }} · Обучение {{ result.train_days || 0 }} дн. · Сессий {{ result.rows[0]?.days }} · Бумаг {{ result.count }}</p>
   <div class="reports" aria-live="polite">
    <article v-for="(row,i) in result.rows" :key="i">
     <strong>{{ i?'Один лидер до 100%':'До 25% на бумагу' }}</strong>
     <b :class="{loss:row.net<0,profit:row.net>0}">{{ row.trades?formatNumber(row.net,2)+' ₽ · '+formatNumber(row.pct,3)+'%':'Нет сделок' }}</b>
     <p>Расходы {{ formatNumber(row.costs,2) }} ₽ · Просадка {{ formatNumber(row.drawdown,2) }}%</p>
     <p>Прибыльных {{ row.wins }} из {{ row.trades }}<span v-if="row.trades"> · {{ formatNumber(100 * row.wins / row.trades, 1) }}%</span> <span v-if="row.concentrated">· С концентрацией {{ row.concentrated }}</span></p>
     <p>По цели {{ row.exits.target??0 }} · По стопу {{ row.exits.stop??0 }} · По времени {{ row.exits.time??0 }}</p>
    </article>
   </div>
  </template>
 </details>
</template>
<style scoped>
.engine {flex:2 1 200px}
.rules {margin-block:12px;color:var(--muted);font-size:var(--font-12)}
.study[open] {border-color:var(--border-strong)}
.study > summary {font-size:var(--font-14)}
.study {flex:none}
.study select,.study input {height:40px;font-size:var(--font-13)}
.study .reports article {background:var(--surface);border-color:var(--border);border-radius:var(--radius-lg)}
.study .reports article:last-child {background:color-mix(in srgb,var(--selected) 48%,var(--surface))}
.study form {padding-block:8px}

.fees {padding:8px}.fees label{margin-top:8px}.study{padding:12px 16px;border:1px solid var(--border);background:var(--glass);border-radius:var(--radius-lg);font-size:var(--font-13);min-width:0}
summary{cursor:pointer;font-weight:600}summary span,p,label{color:var(--muted);font-size:var(--font-12)}summary span{margin-left:8px}
form,.reports{display:flex;align-items:end;gap:12px;flex-wrap:wrap}
label{display:grid;gap:6px;flex:1 1 105px;min-width:0}.universe{flex:2 1 190px}
select,input,article{background:var(--raised);border:1px solid var(--border-strong);color:var(--text);border-radius:var(--radius-sm);padding:9px;min-width:0}
article{flex:1 1 270px;padding:14px}b{display:block;font-size:18px;margin-top:8px;font-variant-numeric:tabular-nums}
.loss,[role=alert]{color:var(--negative)}.profit{color:var(--positive)}
</style>
