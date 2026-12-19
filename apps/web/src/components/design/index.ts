/** Shared Element Plus controls. Keep domain views independent of the UI vendor. */
import { computed, defineComponent, h, inject, provide, ref, watch, Fragment, type InjectionKey, type Ref, type VNode } from 'vue'
import { ElButton, ElSelect, ElOption, ElInput, ElInputNumber, ElSwitch, ElTag, ElAlert, ElDialog, ElDrawer, ElProgress, ElTable, ElTableColumn, ElPagination, ElMessage, ElMessageBox, ElRadioGroup, ElRadioButton } from 'element-plus'

const size = (x: unknown) => x === 'small' ? 'small' : x === 'large' ? 'large' : 'default'
const tone = (x: unknown) => ({ danger:'danger', error:'danger', success:'success', warn:'warning', warning:'warning', info:'info', secondary:'info', contrast:'info' }[String(x)] || 'primary')
const alertTone = (x: unknown) => tone(x) === 'danger' ? 'error' : tone(x) === 'primary' ? 'info' : tone(x)
const val = (obj: any, key: unknown) => key ? obj?.[String(key)] : obj

export const Button = defineComponent({
  name:'TpButton', inheritAttrs:false,
  props:{ label:String, severity:String, size:String, loading:Boolean, disabled:Boolean, outlined:Boolean, text:Boolean, icon:String, type:String },
  setup(p,{attrs,slots}) { return ()=>h(ElButton as any,{ ...attrs,size:size(p.size),type:p.severity==='secondary'?'default':tone(p.severity),plain:p.outlined,text:p.text,loading:p.loading,disabled:p.disabled,nativeType:p.type||'button' },
    {default:()=>h("span",{class:"ds-button-content"},[slots.icon?.(),p.label,slots.default?.()])}) }
})

function select(multiple:boolean) {
  return defineComponent({
    name:multiple?'TpMultiSelect':'TpSelect',inheritAttrs:false,
    props:{ modelValue:null, options:{type:Array,default:()=>[]},optionLabel:String,optionValue:String,optionDisabled:String,filter:Boolean,filterFields:Array,showClear:Boolean,loading:Boolean,disabled:Boolean,placeholder:String,size:String,inputId:String,maxSelectedLabels:Number,selectionLimit:Number,selectedItemsLabel:String,display:String },
    emits:{'update:modelValue':(_v:any)=>true},
    setup(p,{attrs,slots,emit}) {
      const search=ref('')
      const options=computed(()=> p.options.filter(o=>!search.value || (p.filterFields?.length?p.filterFields:[p.optionLabel]).some(k=>String(val(o,k)??'').toLocaleLowerCase().includes(search.value.toLocaleLowerCase()))))
      return ()=>h(ElSelect as any,{ ...attrs,id:p.inputId||attrs.id,modelValue:p.modelValue,multiple,filterable:p.filter,filterMethod:p.filter?(s:string)=>{search.value=s}:undefined,
        onVisibleChange:(open:boolean)=>{if(!open)search.value=''},clearable:p.showClear||multiple,disabled:p.disabled,loading:p.loading,placeholder:p.placeholder,size:size(p.size),
        collapseTags:multiple,collapseTagsTooltip:multiple,maxCollapseTags:p.maxSelectedLabels||2,multipleLimit:p.selectionLimit||0,
        valueOnClear:()=>multiple?[]:null,emptyValues:[null,undefined,''],noDataText:'Нет данных',noMatchText:'Ничего не найдено',
        'onUpdate:modelValue':(v:any)=>emit('update:modelValue',v) },
        {default:()=>options.value.map((o:any)=>h(ElOption as any,{key:String(val(o,p.optionValue)),value:val(o,p.optionValue),label:String(val(o,p.optionLabel)??''),disabled:!!(p.optionDisabled&&val(o,p.optionDisabled))},slots.option?{default:()=>slots.option?.({option:o})}:undefined)),
         empty:slots.empty, ...(slots.value?{label:({value}:any)=>slots.value?.({value,placeholder:p.placeholder})}:{})})
    }
  })
}
export const Select=select(false)
export const MultiSelect=select(true)

export const InputText=defineComponent({
  name:'TpInput',inheritAttrs:false,props:{modelValue:null,size:String,invalid:Boolean},emits:{'update:modelValue':(_v:any)=>true},
  setup(p,{attrs,emit}){return ()=>h(ElInput as any,{...attrs,size:size(p.size),modelValue:p.modelValue??'',class:[attrs.class,{'ds-invalid':p.invalid}],'onUpdate:modelValue':(v:string)=>emit('update:modelValue',v)})}
})
export const Textarea=defineComponent({
  name:'TpTextarea',inheritAttrs:false,props:{modelValue:null,invalid:Boolean},emits:{'update:modelValue':(_v:any)=>true},
  setup(p,{attrs,emit}){return ()=>h(ElInput as any,{...attrs,type:'textarea',modelValue:p.modelValue??'',class:[attrs.class,{'ds-invalid':p.invalid}],'onUpdate:modelValue':(v:string)=>emit('update:modelValue',v)})}
})
export const InputNumber=defineComponent({
  name:'TpNumber',inheritAttrs:false,props:{modelValue:null,min:Number,max:Number,step:Number,minFractionDigits:Number,maxFractionDigits:Number,allowEmpty:{type:Boolean,default:true},showButtons:Boolean,inputId:String,size:String,invalid:Boolean,disabled:Boolean,useGrouping:Boolean,mode:String},
  emits:{'update:modelValue':(_v:any)=>true},
  setup(p,{attrs,emit}){return ()=>h(ElInputNumber as any,{...attrs,id:p.inputId||attrs.id,modelValue:p.modelValue??undefined,min:p.min,max:p.max,step:p.step||1,precision:p.maxFractionDigits,controls:p.showButtons,disabled:p.disabled,size:size(p.size),class:[attrs.class,{'ds-invalid':p.invalid}],valueOnClear:p.allowEmpty?null:p.min??0,'onUpdate:modelValue':(v:any)=>emit('update:modelValue',v??null)})}
})
export const SelectButton=defineComponent({
  name:'TpSegmented',inheritAttrs:false,props:{modelValue:null,options:{type:Array,default:()=>[]},optionLabel:String,optionValue:String,allowEmpty:Boolean,disabled:Boolean},emits:{'update:modelValue':(_v:any)=>true},
  setup(p,{attrs,emit}){return ()=>h(ElRadioGroup as any,{...attrs,modelValue:p.modelValue,disabled:p.disabled,size:'default','onUpdate:modelValue':(v:any)=>emit('update:modelValue',v)},()=>p.options.map(o=>h(ElRadioButton as any,{key:String(val(o,p.optionValue)),value:val(o,p.optionValue),label:String(val(o,p.optionLabel))},()=>String(val(o,p.optionLabel)))))}
})
export const ToggleSwitch=defineComponent({props:{modelValue:Boolean},emits:{'update:modelValue':(_v:any)=>true},setup(p,{attrs,emit}){return ()=>h(ElSwitch as any,{...attrs,modelValue:p.modelValue,'onUpdate:modelValue':(v:any)=>emit('update:modelValue',v)})}})
export const Tag=defineComponent({props:{value:null,severity:String},setup(p,{attrs,slots}){return ()=>h(ElTag as any,{...attrs,type:tone(p.severity),effect:'plain',size:'small'},()=>slots.default?.()??String(p.value??''))}})
export const Message=defineComponent({props:{severity:String,closable:Boolean},setup(p,{attrs,slots}){return ()=>h(ElAlert as any,{...attrs,type:alertTone(p.severity),closable:p.closable,showIcon:true}, {title:()=>slots.default?.()})}})
export const ProgressBar=defineComponent({props:{value:Number,showValue:{type:Boolean,default:true},status:String},setup(p,{attrs}){return ()=>h(ElProgress as any,{...attrs,percentage:Math.max(0,Math.min(100,p.value??0)),showText:p.showValue,status:p.status==='error'?'exception':p.status==='success'?'success':undefined})}})
function overlay(drawer:boolean) {
  return defineComponent({name:drawer?'TpDrawer':'TpDialog',inheritAttrs:false,
    props:{visible:Boolean,header:String,modal:{type:Boolean,default:true},showHeader:{type:Boolean,default:true},dismissableMask:{type:Boolean,default:true},draggable:Boolean,position:String,contentClass:String,pt:Object},
    emits:{'update:visible':(_v:boolean)=>true,hide:()=>true},
    setup(p,{attrs,slots,emit}){return ()=>h((drawer?ElDrawer:ElDialog) as any,{...attrs,modelValue:p.visible,title:p.header,modal:p.modal,showClose:p.showHeader,withHeader:p.showHeader,closeOnClickModal:p.dismissableMask,draggable:p.draggable,direction:p.position==='left'?'ltr':'rtl',size:drawer?((attrs.style as any)?.width||'min(480px, 100vw)'):undefined,width:!drawer?(attrs.style as any)?.width||'min(560px, 94vw)':undefined,appendToBody:true,'onUpdate:modelValue':(v:boolean)=>emit('update:visible',v),onClosed:()=>emit('hide')},
    {default:()=>h('div',{class:p.contentClass},slots.default?.()),header:p.showHeader?slots.header:()=>null,footer:slots.footer})}
  })
}
export const Dialog=overlay(false), Drawer=overlay(true)

type TabsContext={value:Ref<any>,change:(v:any)=>void}
const tabKey:InjectionKey<TabsContext>=Symbol('tabs')
export const Tabs=defineComponent({props:{value:null},emits:{'update:value':(_v:any)=>true},setup(p,{emit,slots,attrs}){provide(tabKey,{value:computed(()=>p.value),change:v=>emit('update:value',v)});return ()=>h('div',{...attrs,class:[attrs.class,'ds-tabs']},slots.default?.())}})
export const TabList=defineComponent({setup(_,{slots}){return ()=>h('div',{class:'ds-tablist',role:'tablist'},slots.default?.())}})
export const TabPanels=defineComponent({setup(_,{slots}){return ()=>h('div',{class:'ds-tabpanels'},slots.default?.())}})
export const Tab=defineComponent({props:{value:null},setup(p,{slots}){const ctx=inject(tabKey)!;return ()=>h('button',{type:'button',role:'tab','aria-selected':ctx.value.value===p.value,class:['ds-tab',{'ds-tab-active':ctx.value.value===p.value}],onClick:()=>ctx.change(p.value),onKeydown:(event:KeyboardEvent)=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();const buttons=Array.from((event.currentTarget as HTMLElement).parentElement?.querySelectorAll<HTMLButtonElement>('[role=tab]')??[]);const i=buttons.indexOf(event.currentTarget as HTMLButtonElement);const next=event.key==='Home'?0:event.key==='End'?buttons.length-1:(i+(event.key==='ArrowRight'?1:-1)+buttons.length)%buttons.length;buttons[next]?.focus();buttons[next]?.click()}},slots.default?.())}})
export const TabPanel=defineComponent({props:{value:null},setup(p,{slots}){const ctx=inject(tabKey)!;return ()=>ctx.value.value===p.value?h('div',{role:'tabpanel',class:'ds-tabpanel'},slots.default?.()):null}})

export const Column=defineComponent({name:'TpColumn',props:{field:String,header:String,sortable:Boolean,frozen:Boolean},setup(){return ()=>null}})
export interface DataTableSortEvent {sortField?:string|((item:any)=>string);sortOrder?:1|-1|0|null}
const flatten=(vs:VNode[]):VNode[]=>vs.flatMap(v=>v.type===Fragment&&Array.isArray(v.children)?flatten(v.children as VNode[]):v.type===Column?[v]:[])
export const DataTable=defineComponent({
  name:'TpTable',inheritAttrs:false,props:{value:{type:Array,default:()=>[]},dataKey:String,size:String,scrollable:Boolean,scrollHeight:String,rows:{type:Number,default:25},paginator:Boolean,selectionMode:String,selection:null,emptyMessage:String,sortField:String,sortOrder:Number,loading:Boolean,removableSort:Boolean,responsiveLayout:String},
  emits:{'update:selection':(_v:any)=>true,'row-select':(_v:any)=>true,sort:(_v:DataTableSortEvent)=>true},
  setup(p,{attrs,slots,emit}){
    const page=ref(1),order=ref<{prop:string;order:string|null}>({prop:'',order:null})
    watch(()=>p.value,()=>{page.value=Math.min(page.value,Math.max(1,Math.ceil(p.value.length/p.rows)))})
    const data=computed(()=>{const result=[...p.value] as any[];const {prop,order:dir}=order.value;if(prop&&dir&&!p.sortField)result.sort((a,b)=>{const x=a?.[prop],y=b?.[prop];if(x==null)return y==null?0:1;if(y==null)return -1;return (typeof x==='number'&&typeof y==='number'?x-y:String(x).localeCompare(String(y),'ru',{numeric:true}))*(dir==='ascending'?1:-1)});return p.paginator?result.slice((page.value-1)*p.rows,page.value*p.rows):result})
    function sortChanged(e:{prop:string;order:string|null}){order.value=e;page.value=1;emit('sort',{sortField:e.prop,sortOrder:e.order==='ascending'?1:e.order==='descending'?-1:0})}
    function pick(r:any){if(p.selectionMode){emit('update:selection',r);emit('row-select',{data:r})}}
    return ()=>h('div',{...attrs,class:[attrs.class,'ds-table',{'ds-table-selectable':!!p.selectionMode}],'aria-busy':p.loading},[
      p.loading?h('div',{role:'status',class:'u-muted ds-table-loading'},'Загрузка…'):null,
      h(ElTable as any,{data:data.value,rowKey:p.dataKey,size:size(p.size),maxHeight:p.scrollHeight&&p.scrollHeight!=='flex'?p.scrollHeight:undefined,emptyText:p.emptyMessage||'Нет данных',highlightCurrentRow:!!p.selectionMode,
        rowClassName:({row}:any)=>p.selection&&(p.dataKey?row[p.dataKey]===p.selection[p.dataKey]:row===p.selection)?'ds-row-selected':'',
        defaultSort:p.sortField?{prop:p.sortField,order:p.sortOrder===1?'ascending':'descending'}:undefined,onSortChange:sortChanged,onRowClick:pick},
      {default:()=>flatten(slots.default?.()??[]).map((v,i)=>{const c=v.props||{},style=typeof c.style==='string'?c.style:'';const w=style.match(/(?:^|;)\s*width:\s*(\d+)px/)?.[1],min=style.match(/min-width:\s*(\d+)px/)?.[1];const s=v.children as any;return h(ElTableColumn as any,{key:v.key??i,prop:c.field,label:c.header,sortable:c.sortable!==undefined&&c.sortable!==false?'custom':false,fixed:c.frozen!==undefined&&c.frozen!==false?true:undefined,width:w,minWidth:min||(!w?100:undefined)},s?.body?{default:({row,$index}:any)=>s.body({data:row,index:$index})}:undefined)}),empty:slots.empty}),
      p.paginator&&p.value.length>p.rows?h(ElPagination as any,{currentPage:page.value,pageSize:p.rows,total:p.value.length,layout:'prev, pager, next',small:true,'onUpdate:currentPage':(v:number)=>page.value=v}):null
    ])
  }
})
export const useToast=()=>({add:(m:any)=>ElMessage({message:[m.summary,m.detail].filter(Boolean).join(' — '),type:alertTone(m.severity) as any,duration:m.life||4000,showClose:true})})
export const useConfirm=()=>({require:(m:any)=>{void ElMessageBox.confirm(m.message,m.header||'Подтверждение',{confirmButtonText:m.acceptLabel||'Подтвердить',cancelButtonText:m.rejectLabel||'Отмена',type:'warning',confirmButtonClass:m.acceptClass?.includes('danger')?'el-button--danger':undefined,closeOnClickModal:false}).then(()=>m.accept?.(),()=>m.reject?.())}})
