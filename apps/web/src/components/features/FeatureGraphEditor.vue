<script setup lang="ts">
/**
 * Feature graph editor (Vue Flow).
 *
 * A feature graph is a DAG of canonical node kinds:
 * `Source → Resample → Indicators → Normalize → Assemble → ModelInput` plus an
 * optional `Label` branch that must stay isolated from `ModelInput`.
 *
 * The backend validates and executes the graph; this component only edits the
 * definition and delegates every semantic rule (units, warmup, label isolation,
 * cycles) to `POST /api/feature-graphs/validate` and the synchronous
 * `POST /api/datasets/{manifest_id}/feature-graphs/run`.
 */
import { computed, ref, shallowRef, watch } from 'vue'
import { VueFlow, useVueFlow, type Connection, type Edge, type Node } from '@vue-flow/core'
import { Handle, Position } from '@vue-flow/core'
import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import Button from 'primevue/button'
import Select from 'primevue/select'
import InputText from 'primevue/inputtext'
import InputNumber from 'primevue/inputnumber'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import {
  Plus,
  Trash2,
  CircleCheck,
  CircleAlert,
  Save,
  Play,
  RefreshCw,
} from 'lucide-vue-next'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import { useFeatureGraphPresets, useFeaturePipelines } from '@/api/queries'
import {
  useFeatureGraphRun,
  useFeatureGraphSave,
  useFeatureGraphValidate,
} from '@/api/mutations'
import { useTasksStore } from '@/stores/tasks'
import { ApiError } from '@/api/client'
import { formatInteger } from '@/lib/format'
import type {
  FeatureGraph,
  FeatureGraphEdge,
  FeatureGraphNode,
  FeatureGraphNodeKind,
  FeatureGraphPreset,
  FeatureGraphValidation,
  FeatureGraphValidationIssue,
  GraphRunResponse,
  Pipeline,
} from '@/api/types'

const props = withDefaults(
  defineProps<{
    manifestId?: string | null
  }>(),
  { manifestId: null },
)

const emit = defineEmits<{
  validated: [graph: FeatureGraph]
}>()

const tasks = useTasksStore()

const presets = useFeatureGraphPresets()
const pipelines = useFeaturePipelines()
const validateGraph = useFeatureGraphValidate()
const saveGraph = useFeatureGraphSave()
const runGraph = useFeatureGraphRun()

const FLOW_ID = 'feature-graph'
const { onConnect, fitView } = useVueFlow(FLOW_ID)

/**
 * Remount counter for the canvas. Loading a preset/pipeline replaces every
 * node, and Vue Flow only frames a fresh instance reliably (`fit-view-on-init`);
 * calling `fitView()` right after the swap ran against the old viewport.
 */
const canvasKey = ref(0)

/**
 * Vue Flow emits this once the pane and node dimensions are measured. That is
 * the first moment `fitView` can frame the applied preset graph correctly.
 */
function onPaneReady(): void {
  window.setTimeout(() => fitView({ padding: 0.2 }), 50)
}

/* ------------------------------------------------------------------ graph */

const OBSERVATION_KINDS: FeatureGraphNodeKind[] = [
  'Source',
  'Resample',
  'Indicators',
  'Normalize',
  'Assemble',
  'ModelInput',
  'Label',
]

const KIND_LABELS: Record<string, string> = {
  Source: 'Источник баров',
  Resample: 'Ресемплинг',
  Indicators: 'Индикаторы',
  Normalize: 'Нормализация',
  Assemble: 'Сборка матрицы',
  ModelInput: 'Вход модели',
  Label: 'Метка (изолированная ветка)',
}

/** Canvas palette — only canonical backend kinds, never a UI-only vocabulary. */
const NODE_KINDS = OBSERVATION_KINDS.map((kind) => ({
  label: KIND_LABELS[kind] ?? kind,
  value: kind as string,
}))

/**
 * Default `units` and `params` per kind, mirroring `G._preset_graph` in the
 * backend. The validator is the source of truth; these are only starting values.
 */
interface KindDefaults {
  units: string
  params: Record<string, unknown>
}

const KIND_DEFAULTS: Record<string, KindDefaults> = {
  Source: { units: 'bars', params: { interval_min: 5 } },
  Resample: { units: 'bars_resampled', params: { interval_min: 5 } },
  Indicators: { units: 'features', params: { preset: 'technical', features: [] } },
  Normalize: { units: 'features_normalized', params: { method: 'zscore', fit: 'train_only' } },
  Assemble: { units: 'matrix', params: { drop_non_finite: true } },
  ModelInput: { units: 'matrix', params: { task: 'ranking' } },
  Label: { units: 'labels', params: { horizon_bars: 3, kind: 'forward_return' } },
}

const UNIT_OPTIONS = [
  { label: 'bars — сырые бары', value: 'bars' },
  { label: 'bars_resampled — ресемплированные бары', value: 'bars_resampled' },
  { label: 'features — признаки', value: 'features' },
  { label: 'features_normalized — нормализованные признаки', value: 'features_normalized' },
  { label: 'matrix — матрица', value: 'matrix' },
  { label: 'labels — метки', value: 'labels' },
]

/** Payload carried by each canvas node — kept separate from the wire DTO. */
interface GraphNodeData {
  label: string
  kind: FeatureGraphNodeKind
  params: Record<string, unknown>
  /** JSON text edited in the inspector; parsed into `params` on every change. */
  paramsText: string
  paramsError: string
  warmup: number | null
  units: string
  errors: string[]
}

function defaultsOf(kind: FeatureGraphNodeKind): KindDefaults {
  return KIND_DEFAULTS[kind] ?? { units: '', params: {} }
}

/** Vue Flow's `Node` is generic over `data`; read ours through this guard. */
function dataOf(node: Node): GraphNodeData {
  const raw = (node.data ?? {}) as Partial<GraphNodeData>
  const params =
    raw.params && typeof raw.params === 'object' ? (raw.params as Record<string, unknown>) : {}
  return {
    label: typeof raw.label === 'string' && raw.label ? raw.label : node.id,
    kind: typeof raw.kind === 'string' && raw.kind ? raw.kind : 'Source',
    params,
    paramsText: typeof raw.paramsText === 'string' ? raw.paramsText : JSON.stringify(params, null, 2),
    paramsError: typeof raw.paramsError === 'string' ? raw.paramsError : '',
    warmup: typeof raw.warmup === 'number' ? raw.warmup : null,
    units: typeof raw.units === 'string' ? raw.units : '',
    errors: Array.isArray(raw.errors) ? raw.errors : [],
  }
}

function asKind(value: unknown): FeatureGraphNodeKind {
  return typeof value === 'string' ? value : 'Source'
}

const nodes = shallowRef<Node[]>([])
const edges = shallowRef<Edge[]>([])
const graphName = ref('Новый граф признаков')

/* --------------------------------------------------------------- editing */

const selectedNodeId = ref<string | null>(null)

const selectedNode = computed<Node | null>(
  () => nodes.value.find((node) => node.id === selectedNodeId.value) ?? null,
)

const selectedData = computed<GraphNodeData | null>(() =>
  selectedNode.value ? dataOf(selectedNode.value) : null,
)

function clearValidation(): void {
  validation.value = null
  validationError.value = null
  nodeErrors.value = {}
  runError.value = null
}

function nextNodeId(kind: FeatureGraphNodeKind): string {
  const base = kind.toLowerCase().replace(/[^a-z]/g, '') || 'node'
  let index = 1
  let candidate = `${base}_${index}`
  const used = new Set(nodes.value.map((node) => node.id))
  while (used.has(candidate)) {
    index += 1
    candidate = `${base}_${index}`
  }
  return candidate
}

function addNode(kind: string): void {
  const canonical = asKind(kind)
  const defaults = defaultsOf(canonical)
  const id = nextNodeId(canonical)
  const index = nodes.value.length
  const node: Node = {
    id,
    type: 'default',
    position: { x: 100 + (index % 4) * 200, y: 80 + Math.floor(index / 4) * 140 },
    data: {
      label: `${KIND_LABELS[canonical] ?? canonical} ${index + 1}`,
      kind: canonical,
      params: { ...defaults.params },
      paramsText: JSON.stringify(defaults.params, null, 2),
      paramsError: '',
      warmup: canonical === 'Indicators' || canonical === 'Label' ? 0 : null,
      units: defaults.units,
      errors: [] as string[],
    } satisfies GraphNodeData,
  }
  nodes.value = [...nodes.value, node]
  selectedNodeId.value = id
  clearValidation()
}

function removeSelected(): void {
  const id = selectedNodeId.value
  if (!id) return
  nodes.value = nodes.value.filter((node) => node.id !== id)
  edges.value = edges.value.filter((edge) => edge.source !== id && edge.target !== id)
  selectedNodeId.value = null
  clearValidation()
}

function updateSelected(patch: Partial<GraphNodeData>): void {
  const id = selectedNodeId.value
  if (!id) return
  nodes.value = nodes.value.map((node) =>
    node.id === id ? { ...node, data: { ...dataOf(node), ...patch } } : node,
  )
  clearValidation()
}

/** Changing the kind resets units/params to that kind's canonical defaults. */
function updateSelectedKind(value: unknown): void {
  const id = selectedNodeId.value
  if (!id) return
  const kind = asKind(value)
  const defaults = defaultsOf(kind)
  nodes.value = nodes.value.map((node) => {
    if (node.id !== id) return node
    const current = dataOf(node)
    return {
      ...node,
      data: {
        ...current,
        kind,
        units: defaults.units,
        params: { ...defaults.params },
        paramsText: JSON.stringify(defaults.params, null, 2),
        paramsError: '',
        warmup: kind === 'Indicators' || kind === 'Label' ? (current.warmup ?? 0) : null,
      } satisfies GraphNodeData,
    }
  })
  clearValidation()
}

function updateSelectedParamsText(value: unknown): void {
  const id = selectedNodeId.value
  if (!id) return
  const text = typeof value === 'string' ? value : ''
  let parsed: Record<string, unknown> | null = null
  let error = ''
  if (text.trim()) {
    try {
      const candidate: unknown = JSON.parse(text)
      if (candidate && typeof candidate === 'object' && !Array.isArray(candidate)) {
        parsed = candidate as Record<string, unknown>
      } else {
        error = 'Ожидается JSON-объект, например {"interval_min": 5}.'
      }
    } catch {
      error = 'Некорректный JSON: исправьте синтаксис.'
    }
  } else {
    parsed = {}
  }
  nodes.value = nodes.value.map((node) => {
    if (node.id !== id) return node
    const current = dataOf(node)
    return {
      ...node,
      data: {
        ...current,
        paramsText: text,
        paramsError: error,
        ...(parsed === null ? {} : { params: parsed }),
      } satisfies GraphNodeData,
    }
  })
  clearValidation()
}

onConnect((connection: Connection) => {
  const source = connection.source
  const target = connection.target
  if (!source || !target) return
  if (source === target) return
  if (!nodes.value.some((node) => node.id === source) || !nodes.value.some((node) => node.id === target)) {
    return
  }
  if (edges.value.some((edge) => edge.source === source && edge.target === target)) {
    tasks.notifyWarn('Связь уже существует', 'Такое ребро уже есть в графе.')
    return
  }
  // Guard against an obvious cycle; the backend runs the full DAG validation.
  if (createsCycle(nodes.value, edges.value, source, target)) {
    tasks.notifyWarn('Цикл запрещён', 'Граф признаков должен быть ациклическим.')
    return
  }
  const edge: Edge = {
    id: `e-${source}-${target}`,
    source,
    target,
  }
  edges.value = [...edges.value, edge]
  clearValidation()
})

function createsCycle(currentNodes: Node[], currentEdges: Edge[], source: string, target: string): boolean {
  const adjacency = new Map<string, string[]>()
  for (const node of currentNodes) adjacency.set(node.id, [])
  for (const edge of currentEdges) {
    const list = adjacency.get(edge.source) ?? []
    list.push(edge.target)
    adjacency.set(edge.source, list)
  }
  const stack = [target]
  const seen = new Set<string>()
  while (stack.length > 0) {
    const current = stack.pop()
    if (current === undefined) break
    if (current === source) return true
    if (seen.has(current)) continue
    seen.add(current)
    for (const next of adjacency.get(current) ?? []) stack.push(next)
  }
  return false
}

/* --------------------------------------------------------------- wire I/O */

/** Incoming node ids per target — mirrored into the wire `inputs` field. */
function inputsOf(nodeId: string): string[] {
  return edges.value.filter((edge) => edge.target === nodeId).map((edge) => edge.source)
}

function unitsOf(nodeId: string): string {
  const node = nodes.value.find((item) => item.id === nodeId)
  return node ? dataOf(node).units : ''
}

/** Convert the canvas into the API's graph shape (`from`/`to`, canonical kinds). */
function toGraph(): FeatureGraph {
  const graph: FeatureGraph = {
    nodes: nodes.value.map((node) => {
      const data = dataOf(node)
      const wire: FeatureGraphNode = {
        node_id: node.id,
        kind: data.kind,
        label: data.label,
        params: { ...data.params },
        warmup: data.warmup,
        units: data.units,
      }
      const inputs = inputsOf(node.id)
      if (inputs.length > 0) wire.inputs = inputs
      return wire
    }),
    edges: edges.value.map((edge) => {
      const wire: FeatureGraphEdge = { from: edge.source, to: edge.target }
      const units = unitsOf(edge.source)
      if (units) wire.units = units
      return wire
    }),
  }
  if (selectedPreset.value) graph.preset = selectedPreset.value
  return graph
}

/** Load any wire graph (a saved pipeline) back onto the canvas. */
function applyWireGraph(graph: FeatureGraph, name: string): void {
  const sourceNodes = graph.nodes ?? []
  const hasLabelBranch = sourceNodes.some((node) => node.kind === 'Label')
  let mainIndex = 0
  nodes.value = sourceNodes.map((node) => {
    const kind = asKind(node.kind)
    const params = (node.params ?? {}) as Record<string, unknown>
    const data: GraphNodeData = {
      label: node.label ?? node.node_id,
      kind,
      params,
      paramsText: JSON.stringify(params, null, 2),
      paramsError: '',
      warmup: typeof node.warmup === 'number' ? node.warmup : null,
      units: node.units ?? '',
      errors: [],
    }
    const position =
      kind === 'Label' && hasLabelBranch
        ? { x: 60, y: 300 }
        : { x: 60 + mainIndex * 210, y: 110 }
    if (kind !== 'Label') mainIndex += 1
    return {
      id: node.node_id,
      type: 'default',
      position,
      data,
    }
  }) as Node[]
  edges.value = (graph.edges ?? []).map((edge, index) => ({
    id: `e-${edge.from}-${edge.to}-${index}`,
    source: edge.from,
    target: edge.to,
  })) as Edge[]
  graphName.value = name
  selectedNodeId.value = null
  clearValidation()
}

/* ------------------------------------------------------------- validation */

const validation = ref<FeatureGraphValidation | null>(null)
const validationError = ref<ApiError | null>(null)
const nodeErrors = ref<Record<string, string[]>>({})
const runError = ref<ApiError | null>(null)

const validationIssues = computed<FeatureGraphValidationIssue[]>(() => {
  const result = validation.value
  if (!result) return []
  return [...(result.errors ?? []), ...(result.warnings ?? [])]
})

const nodeIds = computed(() => new Set(nodes.value.map((node) => node.id)))

/**
 * Issues that are not tied to a canvas node (e.g. `graph` or a missing
 * `Indicators` node reported under the kind name) are listed globally.
 */
const generalIssues = computed<FeatureGraphValidationIssue[]>(() =>
  validationIssues.value.filter((issue) => !issue.node_id || !nodeIds.value.has(issue.node_id)),
)

const errorCount = computed(() => validation.value?.errors.length ?? 0)
const warningCount = computed(() => validation.value?.warnings.length ?? 0)
const isValid = computed(() => validation.value?.ok === true)

function markNodeErrors(map: Record<string, string[]>): void {
  nodeErrors.value = map
  nodes.value = nodes.value.map((node) => ({
    ...node,
    data: { ...dataOf(node), errors: map[node.id] ?? [] } satisfies GraphNodeData,
  }))
  canvasKey.value += 1
}

function applyValidation(result: FeatureGraphValidation): void {
  validation.value = result
  validationError.value = null
  const map: Record<string, string[]> = {}
  for (const issue of [...(result.errors ?? []), ...(result.warnings ?? [])]) {
    if (!issue.node_id || !nodeIds.value.has(issue.node_id)) continue
    const list = map[issue.node_id] ?? []
    list.push(issue.message)
    map[issue.node_id] = list
  }
  markNodeErrors(map)
}

/** Map a 422 `field_errors` entry (`graph.<node_id>`) back onto its node. */
function applyFieldErrors(error: ApiError): void {
  const map: Record<string, string[]> = {}
  for (const item of error.fieldErrors) {
    const field = item.field ?? ''
    const nodeId = field.startsWith('graph.') ? field.slice('graph.'.length) : field
    if (!nodeId || !nodeIds.value.has(nodeId)) continue
    const list = map[nodeId] ?? []
    list.push(item.message || 'Некорректное значение узла')
    map[nodeId] = list
  }
  if (Object.keys(map).length > 0) markNodeErrors(map)
}

function runValidation(): void {
  if (nodes.value.length === 0) {
    validation.value = {
      ok: false,
      label_isolated: false,
      graph_hash: '',
      warmup: 0,
      order: [],
      feature_ids: [],
      errors: [{ code: 'empty_graph', severity: 'error', message: 'Граф пуст — добавьте хотя бы один узел.' }],
      warnings: [],
    }
    return
  }
  clearValidation()
  const graph = toGraph()
  validateGraph.mutate(graph, {
    onSuccess: (result) => {
      applyValidation(result)
      if (result.ok) emit('validated', graph)
    },
    onError: (error) => {
      const apiError = error instanceof ApiError ? error : new ApiError({ message: String(error) })
      validationError.value = apiError
      applyFieldErrors(apiError)
    },
  })
}

/* ------------------------------------------------------------------- save */

const lastSaved = ref<Pipeline | null>(null)

function runSave(): void {
  const name = graphName.value.trim()
  if (!name) {
    tasks.notifyWarn('Укажите название', 'Название конвейера не может быть пустым.')
    return
  }
  if (nodes.value.length === 0) return
  const graph = toGraph()
  saveGraph.mutate(
    { name, graph, ...(selectedPreset.value ? { preset: selectedPreset.value } : {}) },
    {
      onSuccess: (saved) => {
        lastSaved.value = saved
        tasks.notifySuccess(
          'Конвейер сохранён',
          `Версия ${saved.version}, хэш ${saved.graph_hash.slice(0, 12)}…`,
        )
      },
      onError: (error) => {
        const apiError = error instanceof ApiError ? error : new ApiError({ message: String(error) })
        applyFieldErrors(apiError)
        tasks.notifyError('Не удалось сохранить граф', apiError.displayMessage)
      },
    },
  )
}

/* -------------------------------------------------------------------- run */

const runResult = ref<GraphRunResponse | null>(null)
const horizonBars = computed(() => {
  const label = nodes.value.find((node) => dataOf(node).kind === 'Label')
  const raw = label ? dataOf(label).params.horizon_bars : undefined
  return typeof raw === 'number' && raw > 0 ? Math.round(raw) : 3
})

function runNow(): void {
  const manifestId = props.manifestId
  if (!manifestId || nodes.value.length === 0) return
  clearValidation()
  runResult.value = null
  const graph = toGraph()
  runGraph.mutate(
    {
      manifestId,
      graph,
      ...(selectedPreset.value ? { preset: selectedPreset.value } : {}),
      horizonBars: horizonBars.value,
      previewRows: 50,
    },
    {
      onSuccess: (result) => {
        runResult.value = result
        applyValidation(result.validation)
        if (result.preset) selectedPreset.value = result.preset
        if (result.validation.ok) emit('validated', graph)
        tasks.notifySuccess(
          'Граф пересчитан',
          `${formatInteger(result.rows)} строк, ${formatInteger(result.instruments)} инструментов, warmup ${result.warmup}.`,
        )
      },
      onError: (error) => {
        const apiError = error instanceof ApiError ? error : new ApiError({ message: String(error) })
        runError.value = apiError
        applyFieldErrors(apiError)
        tasks.notifyError('Не удалось пересчитать граф', apiError.displayMessage)
      },
    },
  )
}

const previewColumns = computed(() => (runResult.value?.columns ?? []).slice(0, 12))

/** Session counters embedded in the run's `cache` payload. */
const cacheSummary = computed<{ hits: number; misses: number } | null>(() => {
  const session = runResult.value?.cache?.['session']
  if (!session || typeof session !== 'object') return null
  const record = session as Record<string, unknown>
  const hits = typeof record.hits === 'number' ? record.hits : null
  const misses = typeof record.misses === 'number' ? record.misses : null
  if (hits === null || misses === null) return null
  return { hits, misses }
})

const labelsRows = computed<number | null>(() => {
  const rows = runResult.value?.labels?.['rows']
  return typeof rows === 'number' ? rows : null
})

const validateError = computed(() => validationError.value)

function cellText(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'number') return Number.isFinite(value) ? value.toFixed(4) : '—'
  if (typeof value === 'string') return value
  if (typeof value === 'boolean') return value ? 'да' : 'нет'
  return JSON.stringify(value)
}

/* --------------------------------------------------------------- presets */

const presetOptions = computed(() =>
  (presets.data.value ?? []).map((preset) => ({
    label: preset.label ?? preset.preset_id,
    value: preset.preset_id,
  })),
)

const selectedPreset = ref<string | null>(null)

watch(
  () => presets.data.value,
  (items) => {
    if (!Array.isArray(items) || items.length === 0) return
    if (selectedPreset.value === null) selectedPreset.value = items[0]?.preset_id ?? null
    if (nodes.value.length === 0 && selectedPreset.value) applyPresetGraph(selectedPreset.value)
  },
  { immediate: true },
)

const selectedPresetInfo = computed<FeatureGraphPreset | null>(() => {
  const items = presets.data.value ?? []
  return items.find((item) => item.preset_id === selectedPreset.value) ?? null
})

/** Selecting a preset drops its ready-made graph on the canvas. */
function applyPresetGraph(presetId: string | null): void {
  if (!presetId) return
  const preset = (presets.data.value ?? []).find((item) => item.preset_id === presetId)
  if (!preset?.graph) return
  applyWireGraph(preset.graph, graphName.value)
  selectedPreset.value = presetId
  // Clear the inspector and frame the freshly applied topology so the canvas
  // shows the whole graph — not a clipped left half of it.
  selectedNodeId.value = null
}

function onPresetSelect(value: string | null): void {
  if (!value) return
  applyPresetGraph(value)
  clearValidation()
  tasks.notifyInfo('Граф собран по пресету', 'Узлы и связи готовы — можно проверить и пересчитать.')
}

/* ------------------------------------------------------------- pipelines */

const selectedPipelineId = ref<string | null>(null)

const pipelineOptions = computed(() =>
  (pipelines.data.value?.items ?? []).map((pipeline) => ({
    label: `${pipeline.name} · v${pipeline.version}`,
    value: pipeline.pipeline_id,
  })),
)

function loadSelectedPipeline(): void {
  const id = selectedPipelineId.value
  if (!id) return
  const pipeline = (pipelines.data.value?.items ?? []).find((item) => item.pipeline_id === id)
  if (!pipeline) return
  applyWireGraph(pipeline.graph, pipeline.name)
  selectedPreset.value = pipeline.preset || null
  tasks.notifyInfo('Конвейер загружен', `${pipeline.name} · версия ${pipeline.version}`)
}

/* ---------------------------------------------------------------- derived */

const canRun = computed(
  () => Boolean(props.manifestId) && nodes.value.length > 0 && !runGraph.isPending.value,
)
const canValidate = computed(() => nodes.value.length > 0 && !validateGraph.isPending.value)
const canSave = computed(
  () => nodes.value.length > 0 && graphName.value.trim().length > 0 && !saveGraph.isPending.value,
)

defineExpose({ toGraph, runValidation })
</script>

<template>
  <div class="fge">
    <div class="fge__toolbar">
      <div class="fge__toolbar-left">
        <label class="fge__label" for="fge-preset">Пресет</label>
        <Select
          id="fge-preset"
          :options="presetOptions"
          :model-value="selectedPreset"
          option-label="label"
          option-value="value"
          placeholder="Выберите пресет"
          :loading="presets.isPending.value"
          :disabled="presetOptions.length === 0"
          class="fge__preset-select"
          @update:model-value="onPresetSelect"
        />

        <label class="fge__label" for="fge-name">Название</label>
        <InputText id="fge-name" v-model="graphName" maxlength="80" class="fge__name-input" />
      </div>

      <div class="fge__toolbar-right">
        <Button
          label="Проверить"
          severity="secondary"
          size="small"
          :loading="validateGraph.isPending.value"
          :disabled="!canValidate"
          @click="runValidation"
        >
          <template #icon><CircleCheck :size="14" aria-hidden="true" /></template>
        </Button>
        <Button
          label="Сохранить"
          severity="secondary"
          size="small"
          :loading="saveGraph.isPending.value"
          :disabled="!canSave"
          @click="runSave"
        >
          <template #icon><Save :size="14" aria-hidden="true" /></template>
        </Button>
        <Button
          label="Пересчитать"
          size="small"
          :loading="runGraph.isPending.value"
          :disabled="!canRun"
          :aria-describedby="!props.manifestId ? 'fge-run-reason' : undefined"
          @click="runNow"
        >
          <template #icon><Play :size="14" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <p v-if="!props.manifestId" id="fge-run-reason" class="fge__block-reason">
      Набор данных не выбран: пересчёт признаков недоступен, пока вы не откроете «Данные» и
      не выберете набор. Проверка и сохранение графа работают без набора.
    </p>

    <RetryPanel
      v-if="presets.isError.value && presetOptions.length === 0"
      :error="presets.error.value"
      compact
      title="Пресеты графов недоступны"
      @retry="presets.refetch()"
    />

    <p v-if="selectedPresetInfo" class="fge__preset-note u-muted">
      {{ selectedPresetInfo.description || selectedPresetInfo.label }}
      <template v-if="(selectedPresetInfo.feature_ids ?? []).length > 0">
        · признаков: {{ selectedPresetInfo.feature_ids?.length }}
      </template>
      <template v-if="selectedPresetInfo.graph"> · граф готов к проверке</template>
    </p>

    <div class="fge__body">
      <!-- palette -->
      <aside class="fge__palette" aria-label="Добавление узлов">
        <h3 class="fge__panel-title">Узлы</h3>
        <button
          v-for="kind in NODE_KINDS"
          :key="kind.value"
          type="button"
          class="fge__add"
          @click="addNode(kind.value)"
        >
          <Plus :size="14" aria-hidden="true" />
          <span>{{ kind.label }}</span>
        </button>

        <hr class="u-divider" />

        <div v-if="selectedNode && selectedData" class="fge__inspector">
          <h3 class="fge__panel-title">Выбранный узел</h3>
          <p class="fge__hint u-mono u-muted">{{ selectedNode.id }}</p>

          <label class="fge__label" for="fge-node-label">Название</label>
          <InputText
            id="fge-node-label"
            :model-value="selectedData.label"
            size="small"
            class="fge__inspector-input"
            @update:model-value="(value) => updateSelected({ label: value })"
          />

          <label class="fge__label" for="fge-node-kind">Тип узла</label>
          <Select
            id="fge-node-kind"
            :model-value="selectedData.kind"
            :options="NODE_KINDS"
            option-label="label"
            option-value="value"
            size="small"
            class="fge__inspector-input"
            @update:model-value="updateSelectedKind"
          />

          <label class="fge__label" for="fge-node-units">Выходные единицы</label>
          <Select
            id="fge-node-units"
            :model-value="selectedData.units"
            :options="UNIT_OPTIONS"
            option-label="label"
            option-value="value"
            size="small"
            class="fge__inspector-input"
            @update:model-value="(value) => updateSelected({ units: String(value ?? '') })"
          />

          <label class="fge__label" for="fge-node-warmup">Warmup, баров</label>
          <InputNumber
            id="fge-node-warmup"
            :model-value="selectedData.warmup"
            :min="0"
            :max="5000"
            :use-grouping="false"
            size="small"
            class="fge__inspector-input"
            @update:model-value="
              (value) => updateSelected({ warmup: typeof value === 'number' ? value : null })
            "
          />
          <p class="fge__hint u-muted">
            Для узлов «Индикаторы» и «Метка» warmup обязателен: иначе модель увидит недогретые
            значения.
          </p>

          <label class="fge__label" for="fge-node-params">Параметры (JSON)</label>
          <textarea
            id="fge-node-params"
            :value="selectedData.paramsText"
            rows="5"
            spellcheck="false"
            class="fge__params-input u-mono"
            :aria-invalid="selectedData.paramsError ? 'true' : undefined"
            @input="updateSelectedParamsText(($event.target as HTMLTextAreaElement).value)"
          />
          <p v-if="selectedData.paramsError" class="fge__params-error" role="alert">
            {{ selectedData.paramsError }}
          </p>

          <div v-if="selectedData.errors.length > 0" class="fge__node-errors">
            <p v-for="(message, index) in selectedData.errors" :key="index">
              <CircleAlert :size="11" aria-hidden="true" />
              {{ message }}
            </p>
          </div>

          <Button
            label="Удалить узел"
            severity="danger"
            text
            size="small"
            class="fge__delete"
            @click="removeSelected"
          >
            <template #icon><Trash2 :size="13" aria-hidden="true" /></template>
          </Button>
        </div>

        <p v-else class="fge__hint u-muted">
          Выберите узел на холсте, чтобы изменить его свойства. Соединяйте узлы,
          протягивая связь от выхода к входу.
        </p>
      </aside>

      <!-- canvas -->
      <div class="fge__canvas-wrap">
        <div class="fge__canvas-head">
          <div class="fge__canvas-stats">
            <Tag :value="`${nodes.length} узлов`" severity="secondary" />
            <Tag :value="`${edges.length} связей`" severity="secondary" />
          </div>
          <Button
            aria-label="Поместить граф в вид"
            severity="secondary"
            text
            size="small"
            @click="fitView({ padding: 0.2 })"
          >
            <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
          </Button>
        </div>

        <div v-if="nodes.length === 0" class="fge__canvas-empty">
          <EmptyState
            title="Граф пуст"
            description="Добавьте узлы слева: Source → Resample → Indicators → Normalize → Assemble → ModelInput и, при необходимости, отдельную ветку Label от Source."
            compact
          />
        </div>

        <VueFlow
          v-else
          :key="canvasKey"
          :id="FLOW_ID"
          v-model:nodes="nodes"
          v-model:edges="edges"
          class="fge__flow"
          :min-zoom="0.3"
          :max-zoom="2"
          fit-view-on-init
          @pane-ready="onPaneReady"
          @node-click="(event) => (selectedNodeId = event.node.id)"
          @pane-click="selectedNodeId = null"
        >
          <template #node-default="nodeProps">
            <div
              :class="[
                'fge-node',
                `fge-node--${String(nodeProps.data?.kind ?? 'Source').toLowerCase()}`,
                { 'fge-node--error': (nodeProps.data?.errors ?? []).length > 0 },
              ]"
            >
              <Handle type="target" :position="Position.Left" />
              <span class="fge-node__kind">
                {{ KIND_LABELS[String(nodeProps.data?.kind ?? '')] ?? nodeProps.data?.kind ?? 'узел' }}
              </span>
              <strong class="fge-node__label">{{ nodeProps.data?.label }}</strong>
              <span v-if="nodeProps.data?.units" class="fge-node__meta u-mono">
                {{ nodeProps.data?.units }}
              </span>
              <span v-if="nodeProps.data?.warmup !== null && nodeProps.data?.warmup !== undefined" class="fge-node__meta">
                warmup {{ nodeProps.data.warmup }}
              </span>
              <Handle type="source" :position="Position.Right" />
            </div>
          </template>
        </VueFlow>

        <div v-if="validation || validateError || runError" class="fge__validation">
          <Message
            v-if="validateError"
            severity="error"
            :closable="false"
            class="fge__message"
          >
            Проверка не удалась: {{ validateError.displayMessage }}
          </Message>
          <Message
            v-if="runError"
            severity="error"
            :closable="false"
            class="fge__message"
          >
            Пересчёт не удался: {{ runError.displayMessage }}
          </Message>

          <template v-if="validation">
            <Message
              :severity="isValid ? 'success' : 'error'"
              :closable="false"
              class="fge__message"
            >
              <div class="fge__verdict">
                <component :is="isValid ? CircleCheck : CircleAlert" :size="15" aria-hidden="true" />
                <span v-if="isValid">
                  Граф корректен — можно запускать пересчёт.
                  <template v-if="validation.warmup"> Warmup: {{ validation.warmup }} бар.</template>
                  <template v-if="validation.graph_hash">
                    Хэш: <span class="u-mono">{{ validation.graph_hash.slice(0, 12) }}…</span>
                  </template>
                </span>
                <span v-else>
                  Ошибок: {{ errorCount }}<template v-if="warningCount">, предупреждений: {{ warningCount }}</template>.
                  Исправьте узлы и проверьте снова.
                </span>
              </div>
            </Message>

            <ul v-if="generalIssues.length > 0" class="fge__issues">
              <li v-for="(issue, index) in generalIssues" :key="index">
                <CircleAlert :size="11" aria-hidden="true" />
                <span v-if="issue.node_id" class="u-mono">{{ issue.node_id }}</span>
                <span>{{ issue.message }}</span>
                <span v-if="issue.severity === 'warning'" class="fge__issue-kind">предупреждение</span>
              </li>
            </ul>

            <p v-if="validation.feature_ids.length > 0" class="fge__hint u-muted">
              Признаки ({{ validation.feature_ids.length }}):
              <span class="u-mono">{{ validation.feature_ids.join(', ') }}</span>
            </p>
          </template>
        </div>
      </div>
    </div>

    <!-- saved pipelines -->
    <section class="fge__section" aria-label="Сохранённые конвейеры">
      <h3 class="fge__panel-title">Сохранённые конвейеры</h3>
      <RetryPanel
        v-if="pipelines.isError.value"
        :error="pipelines.error.value"
        compact
        title="Список конвейеров недоступен"
        @retry="pipelines.refetch()"
      />
      <div v-else class="fge__row">
        <Select
          v-model="selectedPipelineId"
          :options="pipelineOptions"
          option-label="label"
          option-value="value"
          placeholder="Выберите сохранённый конвейер"
          :loading="pipelines.isPending.value"
          :disabled="pipelineOptions.length === 0"
          class="fge__pipeline-select"
          aria-label="Сохранённый конвейер"
        />
        <Button
          label="Загрузить на холст"
          severity="secondary"
          size="small"
          :disabled="!selectedPipelineId"
          @click="loadSelectedPipeline"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
        <span v-if="!pipelines.isPending.value && pipelineOptions.length === 0" class="fge__hint u-muted">
          Сохранённых конвейеров пока нет — сохраните граф, чтобы он появился в списке.
        </span>
      </div>
    </section>

    <!-- last save -->
    <Message v-if="lastSaved" severity="success" :closable="false" class="fge__message">
      Сохранено: «{{ lastSaved.name }}», версия {{ lastSaved.version }},
      <span class="u-mono">{{ lastSaved.pipeline_id }}</span>, хэш
      <span class="u-mono">{{ lastSaved.graph_hash.slice(0, 12) }}…</span>
    </Message>

    <!-- run result -->
    <section v-if="runResult" class="fge__section" aria-label="Результат пересчёта">
      <h3 class="fge__panel-title">Результат пересчёта</h3>
      <div class="fge__result-meta">
        <Tag :value="`${formatInteger(runResult.rows)} строк`" severity="secondary" />
        <Tag :value="`${formatInteger(runResult.instruments)} инструментов`" severity="secondary" />
        <Tag :value="`warmup ${runResult.warmup}`" severity="secondary" />
        <Tag :value="`${runResult.feature_ids.length} признаков`" severity="secondary" />
        <Tag :value="runResult.preset" severity="secondary" />
        <Tag
          :value="runResult.validation.label_isolated ? 'label-ветка изолирована' : 'label не изолирована'"
          :severity="runResult.validation.label_isolated ? 'success' : 'warn'"
        />
      </div>
      <p class="fge__hint u-muted">
        Хэш графа: <span class="u-mono">{{ runResult.graph_hash }}</span> ·
        хэш набора: <span class="u-mono">{{ runResult.dataset_hash }}</span>
        <template v-if="cacheSummary">
          · кэш: попаданий {{ cacheSummary.hits }}, промахов {{ cacheSummary.misses }}
        </template>
      </p>
      <p v-if="runResult.labels" class="fge__hint u-muted">
        Метки: {{ formatInteger(labelsRows) }} строк.
      </p>
      <div v-if="runResult.preview.length > 0" class="fge__table-wrap">
        <table class="fge__table">
          <caption class="u-visually-hidden">
            Предпросмотр первых {{ runResult.preview.length }} строк материализованных признаков
          </caption>
          <thead>
            <tr>
              <th v-for="column in previewColumns" :key="column" scope="col">{{ column }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, rowIndex) in runResult.preview" :key="rowIndex">
              <td v-for="column in previewColumns" :key="column" class="u-tabular">
                {{ cellText(row[column]) }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="runResult.preview.length === 0" class="fge__hint u-muted">
        Предпросмотр пуст: после warmup не осталось строк.
      </p>
      <p v-if="runResult.columns.length > previewColumns.length" class="fge__hint u-muted">
        Показаны первые {{ previewColumns.length }} из {{ runResult.columns.length }} колонок;
        полный список: <span class="u-mono">{{ runResult.columns.join(', ') }}</span>.
      </p>
    </section>
  </div>
</template>

<style scoped>
.fge {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.fge__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.fge__toolbar-left,
.fge__toolbar-right {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.fge__label {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.fge__preset-select {
  min-width: 180px;
}

.fge__name-input {
  width: 200px;
  max-width: 100%;
}

.fge__pipeline-select {
  min-width: 260px;
  max-width: 100%;
}

.fge__block-reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.4;
}

.fge__preset-note {
  font-size: 10px;
  line-height: 1.45;
  margin: 0;
}

.fge__body {
  display: grid;
  grid-template-columns: 240px minmax(0, 1fr);
  gap: var(--space-3);
  min-height: 420px;
}

.fge__palette {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
  padding: var(--space-3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

.fge__panel-title {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--muted);
  margin: 0;
}

.fge__add {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-height: var(--control-sm);
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--text);
  font-size: var(--font-12);
  cursor: pointer;
}

.fge__add:hover {
  background: var(--hover);
  border-color: var(--primary);
}

.fge__add:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 1px;
}

.fge__inspector {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.fge__inspector-input {
  width: 100%;
  margin-bottom: var(--space-2);
}

.fge__params-input {
  width: 100%;
  min-height: 84px;
  padding: var(--space-2);
  margin-bottom: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--text);
  font-size: 11px;
  line-height: 1.4;
  resize: vertical;
}

.fge__params-input:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 1px;
}

.fge__params-error,
.fge__node-errors {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
  color: var(--negative);
  margin: 0 0 var(--space-2);
  line-height: 1.35;
}

.fge__node-errors p {
  display: flex;
  align-items: flex-start;
  gap: 3px;
  line-height: 1.35;
  margin: 0;
}

.fge__delete {
  align-self: flex-start;
}

.fge__hint {
  font-size: 10px;
  line-height: 1.45;
  margin: 0;
}

.fge__canvas-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
  min-height: 420px;
  background: var(--canvas);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  overflow: hidden;
  position: relative;
}

.fge__canvas-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border-bottom: 1px solid var(--border);
  background: var(--surface);
  flex-shrink: 0;
}

.fge__canvas-stats {
  display: flex;
  gap: var(--space-2);
}

.fge__canvas-empty {
  flex: 1 1 auto;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-3);
}

.fge__flow {
  flex: 1 1 auto;
  height: 360px;
  background: var(--canvas);
}

.fge-node {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 130px;
  max-width: 220px;
  padding: var(--space-2);
  border: 1.5px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  font-size: 11px;
  color: var(--text);
}

.fge-node--source {
  border-color: var(--chart-crosshair);
}

.fge-node--modelinput {
  border-color: var(--primary);
  background: var(--selected);
}

.fge-node--label {
  border-color: var(--warning);
}

.fge-node--error {
  border-color: var(--negative);
  box-shadow: 0 0 0 2px var(--negative-soft);
}

.fge-node__kind {
  font-size: 9px;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--muted);
  font-weight: 700;
}

.fge-node__label {
  font-size: var(--font-12);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fge-node__meta {
  font-size: 9px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fge__validation {
  padding: var(--space-2) var(--space-3) var(--space-3);
  background: var(--surface);
  border-top: 1px solid var(--border);
  flex-shrink: 0;
}

.fge__message {
  font-size: 11px;
}

.fge__verdict {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.fge__issues {
  list-style: none;
  margin: var(--space-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
}

.fge__issues li {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  color: var(--warning);
  line-height: 1.4;
}

.fge__issue-kind {
  font-size: 9px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.fge__section {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  min-width: 0;
}

.fge__row {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.fge__result-meta {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.fge__table-wrap {
  max-width: 100%;
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
}

.fge__table {
  width: 100%;
  border-collapse: collapse;
  font-size: 11px;
  white-space: nowrap;
}

.fge__table th,
.fge__table td {
  padding: var(--space-1) var(--space-2);
  border-bottom: 1px solid var(--border);
  text-align: left;
}

.fge__table th {
  position: sticky;
  top: 0;
  background: var(--surface);
  font-size: 10px;
  font-weight: 700;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.fge__table tr:last-child td {
  border-bottom: 0;
}

/* Vue Flow theme bridge — keep the canvas on our tokens. */
.fge__flow :deep(.vue-flow__node) {
  padding: 0;
  border: 0;
  background: transparent;
  box-shadow: none;
}

.fge__flow :deep(.vue-flow__edge-path) {
  stroke: var(--chart-crosshair);
  stroke-width: 1.5;
}

.fge__flow :deep(.vue-flow__handle) {
  width: 8px;
  height: 8px;
  background: var(--primary);
  border: 1.5px solid var(--surface);
}

.fge__flow :deep(.vue-flow__controls) {
  display: none;
}

@media (max-width: 1023px) {
  .fge__body {
    grid-template-columns: minmax(0, 1fr);
  }

  .fge__palette {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: flex-start;
  }

  .fge__inspector {
    width: 100%;
  }
}
</style>
