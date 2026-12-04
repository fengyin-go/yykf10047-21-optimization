<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <div v-if="showAction" class="modal-backdrop" data-testid="action-modal">
      <form class="modal" @submit.prevent="submitAction">
        <h3>{{ actionLabel }}</h3>
        <p class="page-desc">{{ actionRow ? `记录 ${actionRow.id}：${actionSummary}` : '' }}</p>
        <label v-for="field in actionFields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-model="actionContext[field]"
            :data-testid="`action-context-${field}`"
            :placeholder="`填写${field}`"
            :required="requiredActionFields.includes(field)"
          />
        </label>
        <p v-if="actionHint" class="page-desc">{{ actionHint }}</p>
        <div class="page-actions">
          <button class="btn" type="button" @click="showAction = false">取消</button>
          <button class="btn primary" data-testid="submit-action" type="submit" :disabled="acting">
            {{ acting ? '提交中…' : '确认' + actionLabel }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" :required="requiredCreateFields.includes(field)" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.filterFields ?? meta.fields.slice(0, 3)
const requiredCreateFields = meta.requiredFields ?? meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const showAction = ref(false)
const acting = ref(false)
const actionName = ref('')
const actionRow = ref<EntryRow | null>(null)
const actionContext = ref<Record<string, string>>({})
const actionFields = computed(() => meta.actionContext?.[actionName.value] ?? [])
const requiredActionFields = computed(() =>
  actionFields.value.filter((field) => !(/班次|受理/.test(field) && actionName.value !== '处理确认')),
)
const actionLabel = computed(() => actionName.value)
const actionHint = computed(() => {
  const row = actionRow.value
  if (!row) return ''
  const registration = String(row['废液登记号'] ?? '')
  if (actionName.value === '领取' && registration) {
    return `本次领取将按登记 ${registration} 绑定偏差台账，同类废液各自独立，不合并。`
  }
  if (actionName.value === '偏差签收') {
    return `签收即确认回执归属；若签收班次与领取班次不同，该登记转交签收班次受理。`
  }
  if (actionName.value === '处理确认') {
    return '只能按本登记的实际受理班次续办；已转交的由签收班次办理，原领取班次不能重复办理。'
  }
  if (actionName.value === '补证' && !String(row['原登记号'] ?? '')) {
    return '只写废液类型的记录无法自动归入；请先核对来源，再补录可追溯的原登记号。'
  }
  if (actionName.value === '核销') {
    return '核销前须确认原登记号可追溯，且原废液登记已完成偏差处置。'
  }
  return ''
})
const actionSummary = computed(() => {
  const row = actionRow.value
  if (!row) return ''
  return meta.fields
    .map((field) => row[field])
    .filter((value) => value !== undefined && value !== null && String(value) !== '')
    .slice(0, 4)
    .join(' / ')
})
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  const fields = meta.actionContext?.[action] ?? []
  if (!fields.length) {
    await performAction(action, row, {})
    return
  }
  actionName.value = action
  actionRow.value = row
  actionContext.value = Object.fromEntries(fields.map((field) => [field, '']))
  const registration = String(row['废液登记号'] ?? '')
  if (action === '领取' && registration) {
    actionContext.value['领取依据'] ||= String(row['领取依据'] ?? '')
  }
  if (action === '偏差签收') {
    actionContext.value['签收班次'] ||= '乙班'
  }
  showAction.value = true
}

async function submitAction() {
  if (!actionRow.value) return
  acting.value = true
  const ok = await performAction(actionName.value, actionRow.value, actionContext.value)
  acting.value = false
  if (ok) showAction.value = false
}

async function performAction(action: string, row: EntryRow, context: Record<string, string>) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action, context)
    if (!result.ok) throw new Error(result.message)
    await reload()
    return true
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
    return false
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>
