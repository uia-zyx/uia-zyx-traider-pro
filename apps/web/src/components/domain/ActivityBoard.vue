<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {Check,Plus,RefreshCw,Activity} from 'lucide-vue-next'
import {apiGet} from '@/api/client'
import {formatDateTime,formatNumber} from '@/lib/format'
type Row={instrument_id:string,ticker:string,score:number,volume:number,width:number,change:number,turnover_proxy?:number,trend:number[]}
type Snapshot={total:number,interval:number,as_of:string|null,rows:Row[]}
const props=defineProps<{manifest:string,picked:string[]}>()
defineEmits<{pick:[id:string,ticker:string]}>()
const data=ref<Snapshot>(), error=ref(false), loading=ref(false)
const mode=ref('Активность'), all=ref(false)
let version=0
async function refresh(){
  const stamp=++version
  error.value=false
  loading.value=true
  data.value=undefined
  try{
    const reply=await apiGet<Snapshot>('/api/datasets/'+encodeURIComponent(props.manifest)+'/activity')
    if(stamp===version)data.value=reply
  }catch{if(stamp===version)error.value=true}
  finally{if(stamp===version)loading.value=false}
}
watch(()=>props.manifest,refresh,{immediate:true})
const rows=computed(()=>{
 const list=[...(data.value?.rows??[])]
 if(mode.value==='Объём')list.sort((a,b)=>b.volume-a.volume)
 if(mode.value==='Оборот')list.sort((a,b)=>(b.turnover_proxy??0)-(a.turnover_proxy??0))
 if(mode.value==='Рост')list.sort((a,b)=>b.change-a.change)
 if(mode.value==='Падение')list.sort((a,b)=>a.change-b.change)
 return all.value?list:list.slice(0,6)
})
function points(values:number[]){
 const min=Math.min(...values), span=Math.max(...values)-min
 return values.map((p,i)=>[i*6,27-24*(p-min)/(span||1)].join(',')).join(' ')
}
</script>
<template>
 <section class="board">
 <header><Activity :size="19"/><h2>Пульс рынка</h2>
 <span v-if="data?.as_of">{{formatDateTime(data.as_of)}} · {{data.interval}} мин</span>
 <button aria-label="Обновить активность" :disabled="loading" @click="refresh"><RefreshCw :size="15"/></button></header>
 <p v-if="loading">Сравниваем закрытые свечи…</p>
 <p v-else-if="error" role="alert">Не удалось загрузить активность. Повторите обновление.</p>
 <template v-else-if="data">
 <nav aria-label="Сортировка акций"><button v-for="name in ['Активность','Объём','Оборот','Рост','Падение']" :key="name" :aria-pressed="mode===name" @click="mode=name">{{name}}</button></nav>
 <div v-if="rows.length" class="line labels"><span>Бумага</span><span class="chart">21 бар</span><span>За бар</span><span>Объём</span><span class="range">Диапазон</span><span class="turnover">Оборот, млн ₽</span><span>Балл</span><span/></div>
 <button v-for="r in rows" :key="r.instrument_id" class="line stock" :aria-pressed="picked.includes(r.instrument_id)" @click="$emit('pick',r.instrument_id,r.ticker)">
 <strong>{{r.ticker}}</strong>
 <svg class="chart" viewBox="0 0 120 30" aria-hidden="true"><polyline :points="points(r.trend)" fill="none" stroke-width="1.8" :stroke="r.trend[20]!>=r.trend[0]!?'var(--positive)':'var(--negative)'"/></svg>
 <b :class="r.change>=0?'up':'down'">{{r.change>0?'+':''}}{{formatNumber(r.change,2)}}%</b>
 <span>{{formatNumber(r.volume,2)}}×</span><span class="range">{{formatNumber(r.width,2)}}%</span>
 <span class="turnover">{{r.turnover_proxy==null?'—':formatNumber(r.turnover_proxy/1e6,1)}}</span><span class="meter">{{formatNumber(r.score,1)}}<i :style="{width:r.score+'%'}"/></span>
 <component :is="picked.includes(r.instrument_id)?Check:Plus" :size="16"/>
 </button>
 <footer><span>В рейтинге {{data.rows.length}} из {{data.total}} · 21 общий бар</span><button v-if="data.rows.length>6" @click="all=!all">{{all?'Свернуть':'Все бумаги'}}</button></footer>
 <details><summary>Как читать рейтинг</summary>Активность: волатильность и диапазон по 30%, относительный объём и медианный оборот по 20%. Оборот приближённо равен цене закрытия × объём. Балл не является прогнозом прибыли.</details>
 </template>
 </section>
</template>
<style scoped>
.board{background:var(--surface);border:1px solid var(--border);border-radius:18px;padding:18px 22px;margin-bottom:16px;font-variant-numeric:tabular-nums}
header,footer,nav,button{display:flex;align-items:center;gap:10px}
h2{font-size:18px;margin:0 auto 0 0}
header>svg,.up{color:var(--positive)}
.down{color:var(--negative)}
header span,footer,details,.labels{font-size:12px;color:var(--muted)}
button{cursor:pointer;color:inherit;background:none;border:0;padding:7px 10px;border-radius:9px;font:inherit}
button:hover,.stock[aria-pressed=true]{background:var(--hover)}
nav{margin:12px 0;gap:4px;font-size:13px;flex-wrap:wrap}
nav button[aria-pressed=true]{background:var(--selected);color:var(--text);font-weight:650}
.line{width:100%;display:grid;grid-template-columns:1fr 1.15fr 1fr 1fr 1fr 1.2fr 1fr 20px;align-items:center;gap:16px;text-align:right;padding:8px 10px}
.line>:first-child,.chart{text-align:left;justify-self:start}
.stock{border-top:1px solid color-mix(in srgb,currentColor 8%,transparent);font-size:14px;border-radius:0;min-height:48px}
.chart{width:min(120px,100%)}
.meter{position:relative;padding:4px 0}
i{position:absolute;bottom:0;right:0;height:2px;background:var(--primary)}
footer{justify-content:space-between;margin:9px 0}
footer button{border:1px solid currentColor}
summary{cursor:pointer}
@media(max-width:720px){.board{padding:12px}.chart,.range,.turnover{display:none}.line{grid-template-columns:1fr 1.25fr 1fr .9fr 16px;gap:4px;padding:6px 0;font-size:12px}nav button{padding:7px 5px}nav{font-size:12px}header{flex-wrap:wrap}header span{order:3;width:100%}footer{font-size:11px}}
</style>
