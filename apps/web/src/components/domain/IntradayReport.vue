<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import Button from 'primevue/button'
import MultiSelect from 'primevue/multiselect'
import {apiGet,ApiError} from '@/api/client'
import {formatNumber} from '@/lib/format'
const props=defineProps<{manifest:string|null, selected:string|null, items:{instrument_id:string,symbol:string}[]}>()
type Row={days:number,trades:number,wins:number,concentrated:number,costs:number,net:number,pct:number,drawdown:number,exits:Record<string,number>}
type Report={train_days:number,start:string,end:string,count:number,rows:Row[]}
const ids=ref<string[]>([])
const learned=ref(false)
const minutes=ref(30),target=ref(.5),stop=ref(.4),commission=ref(.03),slip=ref(.02)
const pending=ref(false),error=ref(''),result=ref<Report|null>(null)
watch(()=>[props.manifest,props.selected],()=>{ids.value=props.selected?[props.selected]:[]},{immediate:true})
const url=computed(()=>{
 const q=new URLSearchParams({learned:String(learned.value)})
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
  const response=await apiGet<Report>(path)
  if(path===url.value)result.value=response
 }catch(e){if(path===url.value)error.value=e instanceof ApiError?e.displayMessage:'Не удалось получить отчёт'}
 finally{pending.value=false}
}
</script>
<template>
 <details class="study">
  <summary>Проверить внутридневную стратегию <span>5 минут — 6 часов</span></summary>
  <p>Только расчёт по локальным пятиминутным свечам с 10 до 18 МСК. Стартовый капитал 1 млн ₽. Заявки не отправляются.</p>
  <form @submit.prevent="run">
   <label>Сигнал<select v-model="learned" aria-label="Источник сигнала"><option :value="false">Пять условий</option><option :value="true">CatBoost · итог сделки</option></select></label>
   <label class="universe">Бумаги · {{ ids.length }} из 24
    <MultiSelect v-model="ids" :options="items" filter option-label="symbol" option-value="instrument_id" :selection-limit="24" :max-selected-labels="2" selected-items-label="Выбрано {0}" placeholder="Выберите бумаги" aria-label="Бумаги для проверки"/>
   </label>
   <label>Удержание, мин<input v-model.number="minutes" type="number" min="5" max="360" step="5" required></label>
   <label>Цель, %<input v-model.number="target" type="number" min="0.5" max="5" step="0.05" required></label>
   <details class="fees"><summary>Стоп и расходы</summary>
   <label>Стоп, %<input v-model.number="stop" type="number" min="0.05" max="5" step="0.05" required></label>
   <label>Продажа, %<input v-model.number="commission" type="number" min="0" max="1" step="0.001" required></label>
   <label>Проскальзывание, %<input v-model.number="slip" type="number" min="0" max="1" step="0.001" required></label>
   </details>
   <Button label="Сравнить" type="submit" size="small" :loading="pending" :disabled="!manifest||!ids.length||pending"/>
  </form>
  <p v-if="learned">Первые две трети сессий используются для обучения, остальные для проверки. Минимум 20 сессий. Порог входа после расходов выше 0,02%.</p>
  <p>До четырёх позиций по 25%. Во втором режиме один лидер {{ learned ? "с прогнозом от 0,15% после расходов" : "с пятью признаками из пяти" }} может занять весь свободный портфель, если других позиций нет. Это повышает риск потерь. При снижении капитала на 2% за день новые входы блокируются до следующей сессии.</p>
  <p v-if="error" role="alert">{{ error }}</p>
  <template v-if="result">
   <p>{{ result.start }} — {{ result.end }} · Обучение {{ result.train_days || 0 }} дн. · Сессий {{ result.rows[0]?.days }} · Бумаг {{ result.count }}</p>
   <div class="reports" aria-live="polite">
    <article v-for="(row,i) in result.rows" :key="i">
     <strong>{{ i?'Один лидер до 100%':'До 25% на бумагу' }}</strong>
     <b :class="{loss:row.net<0,profit:row.net>0}">{{ row.trades?formatNumber(row.net,2)+' ₽ · '+formatNumber(row.pct,3)+'%':'Нет сделок' }}</b>
     <p>Расходы {{ formatNumber(row.costs,2) }} ₽ · Просадка {{ formatNumber(row.drawdown,2) }}%</p>
     <p>Сделок {{ row.trades }} · Прибыльных {{ row.wins }} · С концентрацией {{ row.concentrated }}</p>
     <p>По цели {{ row.exits.target??0 }} · По стопу {{ row.exits.stop??0 }} · По времени {{ row.exits.time??0 }}</p>
    </article>
   </div>
  </template>
 </details>
</template>
<style scoped>
.fees {padding:8px}.fees label{margin-top:8px}.study{padding:12px 16px;border:1px solid var(--border);background:var(--glass);border-radius:var(--radius-lg);font-size:var(--font-13);min-width:0}
summary{cursor:pointer;font-weight:600}summary span,p,label{color:var(--muted);font-size:var(--font-12)}summary span{margin-left:8px}
form,.reports{display:flex;align-items:end;gap:12px;flex-wrap:wrap}
label{display:grid;gap:6px;flex:1 1 105px;min-width:0}.universe{flex:2 1 190px}
select,input,article{background:var(--raised);border:1px solid var(--border-strong);color:var(--text);border-radius:var(--radius-sm);padding:9px;min-width:0}
article{flex:1 1 270px;padding:14px}b{display:block;font-size:18px;margin-top:8px;font-variant-numeric:tabular-nums}
.loss,[role=alert]{color:var(--negative)}.profit{color:var(--positive)}
</style>
