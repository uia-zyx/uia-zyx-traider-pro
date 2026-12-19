import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { h, nextTick } from 'vue'
import { ElInputNumber, ElSelect, ElTable } from 'element-plus'
import { Button, Column, DataTable, InputNumber, Select, Tab, TabList, TabPanel, TabPanels, Tabs } from './index'

describe('Element Plus domain adapters', () => {
  it('keeps actual button actions and disabled state', async () => {
    const click=vi.fn()
    const w=mount(Button,{props:{label:'Проверить',disabled:false},attrs:{onClick:click}})
    await w.get('button').trigger('click')
    expect(click).toHaveBeenCalledOnce()
    await w.setProps({disabled:true})
    expect(w.get('button').attributes('disabled')).toBeDefined()
    w.unmount()
  })
  it('preserves selected values and options', async () => {
    const w=mount(Select,{props:{modelValue:'a',options:[{label:'Акция А',id:'a'},{label:'Акция Б',id:'b'}],optionLabel:'label',optionValue:'id'}})
    expect(w.getComponent(ElSelect).props('modelValue')).toBe('a')
    w.getComponent(ElSelect).vm.$emit('update:modelValue','b')
    expect(w.emitted('update:modelValue')?.[0]).toEqual(['b'])
    w.unmount()
  })
  it('preserves numeric precision, limits and null', async () => {
    const w=mount(InputNumber,{props:{modelValue:.03,min:0,max:10,maxFractionDigits:4}})
    const control=w.getComponent(ElInputNumber)
    expect(control.props('precision')).toBe(4)
    expect(control.props('modelValue')).toBe(.03)
    expect(control.props('min')).toBe(0)
    control.vm.$emit('update:modelValue',undefined)
    expect(w.emitted('update:modelValue')?.[0]).toEqual([null])
    w.unmount()
  })
  it('keeps tables, page limits and row selection', async () => {
    const rows=[{id:'one',amount:3},{id:'two',amount:1},{id:'three',amount:2}]
    const w=mount(DataTable,{props:{value:rows,paginator:true,rows:2,selectionMode:'single',dataKey:'id'},slots:{default:()=>[h(Column,{header:'Сумма',field:'amount',sortable:true})]}})
    const table=w.getComponent(ElTable)
    expect((table.props() as Record<string, unknown>).data).toEqual(rows.slice(0,2))
    table.vm.$emit('row-click',rows[1])
    expect(w.emitted('update:selection')?.[0]).toEqual([rows[1]])
    table.vm.$emit('sort-change',{prop:'amount',order:'ascending'})
    await nextTick()
    expect((table.props() as Record<string, unknown>).data).toEqual([rows[1],rows[2]])
    expect(w.emitted('sort')?.[0]).toEqual([{sortField:'amount',sortOrder:1}])
    w.unmount()
  })
  it('only shows the selected panel',async ()=>{
    const w=mount(Tabs,{props:{value:'a'},slots:{default:()=>[
      h(TabList,{},()=>[h(Tab,{value:'a'},()=> 'Первый'),h(Tab,{value:'b'},()=> 'Второй')]),
      h(TabPanels,{},()=>[h(TabPanel,{value:'a'},()=> 'Панель А'),h(TabPanel,{value:'b'},()=> 'Панель Б')])
    ]}})
    expect(w.text()).toContain('Панель А')
    expect(w.text()).not.toContain('Панель Б')
    await w.findAll('button')[1]!.trigger('click')
    expect(w.emitted('update:value')?.[0]).toEqual(['b'])
    await w.setProps({value:'b'})
    expect(w.text()).toContain('Панель Б')
    w.unmount()
  })
})
