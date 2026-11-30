<script setup lang="ts">
/**
 * 随手记：在页面里直接写 Markdown，一键进知识库。
 *
 * **为什么没有新后端接口**：写完的内容在浏览器里拼成一个 `.md` 文件，走**现成的**
 * `POST /documents/upload`。于是权限判定（KBWriter）、空文件/大小闸门、同库按 sha256 判重、
 * 切块、向量化、状态机、`data/{user}/{kb}/{doc}.md` 的落盘规则，全都复用同一条链路。
 * 单开一条"文本入库"接口就会有两份入库逻辑 —— 迟早一份改了另一份忘（DEVELOPMENT §6）。
 *
 * **为什么正文用原生 textarea 而不是 NInput/富文本**：
 *   1. 工具条要操作选区（加粗、插表格），必须拿到真正的 `<textarea>`；
 *   2. 手机上富文本编辑器会和软键盘抢焦点，而 Markdown 纯文本本来就够用。
 *      预览走 MarkdownBlock（marked → DOMPurify），和模型输出同一套渲染出口。
 *
 * 草稿自动存 localStorage：手机上写到一半被系统回收 WebView、或者误刷新，内容不该丢。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { NAlert, NButton, NEmpty, NSpin, NTag, useDialog, useMessage } from 'naive-ui'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { kbApi, docApi } from '@/api/endpoints'
import { ApiError } from '@/api/client'
import type { DocumentResponse, KbOut } from '@/api/types'
import MarkdownBlock from '@/components/MarkdownBlock.vue'
import { clearNoteDraft, getLastNoteKbId, getNoteDraft, setLastNoteKbId, setNoteDraft } from '@/utils/storage'
import { formatBytes } from '@/utils/format'

const message = useMessage()
const dialog = useDialog()
const route = useRoute()
const router = useRouter()
const queryClient = useQueryClient()

/** 和后端 UPLOAD_MAX_SIZE_MB 同数量级，但纯文本根本到不了；只用来把"太大别塞"说清楚 */
const SOFT_WARN_BYTES = 2 * 1024 * 1024

const kbs = useQuery({ queryKey: ['kbs', 'all'], queryFn: () => kbApi.list({ scope: 'all', size: 50 }) })

/** 只有真能写的库才进下拉：read 授权的库点了也是 403，列出来纯属为难用户。
 *  判定用后端给的 permission / is_owner，**不在前端复制权限矩阵**（和 KbListView 同一条规矩）。 */
const writableKbs = computed<KbOut[]>(() =>
  (kbs.data.value?.items ?? []).filter((item) => item.is_owner || item.permission === 'write')
)

const kbId = ref<string>('')
const title = ref('')
const body = ref('')
const showPreview = ref(false)
const savedAt = ref<number | null>(null)
const restored = ref(false)          // 只在进页面时提示一次"恢复了草稿"
const lastResult = ref<DocumentResponse | null>(null)
const textareaRef = ref<HTMLTextAreaElement | null>(null)

let saveTimer: ReturnType<typeof setTimeout> | null = null

const selectedKb = computed(() => writableKbs.value.find((item) => item.kb_id === kbId.value) ?? null)

const bytes = computed(() => new Blob([body.value]).size)
const charCount = computed(() => body.value.length)
/** 预计切块数：按**这个库自己的** chunk_size 估，比拍一个全局数准（不同库能配不同值） */
const estimatedChunks = computed(() => {
  const size = Number(selectedKb.value?.chunk_size ?? 800) || 800
  return body.value.trim() ? Math.max(1, Math.ceil(body.value.trim().length / size)) : 0
})

const canSubmit = computed(() => Boolean(kbId.value) && body.value.trim().length > 0)

/* ---------------------------------------------------------------- 草稿 */

function persist(): void {
  setNoteDraft({ title: title.value, body: body.value, savedAt: Date.now() })
  savedAt.value = Date.now()
  setLastNoteKbId(kbId.value)
}

/** 输入停顿 600ms 再写：手机打字时每键一次 localStorage 没必要 */
watch([title, body, kbId], () => {
  if (saveTimer) clearTimeout(saveTimer)
  saveTimer = setTimeout(persist, 600)
})

onMounted(() => {
  const draft = getNoteDraft()
  title.value = draft.title
  body.value = draft.body
  savedAt.value = draft.savedAt ?? null
  if (draft.body) restored.value = true

  // 优先用路由里的 kb（从文档页「写一篇」进来），其次上次存的
  const fromRoute = String(route.query.kb_id ?? '')
  const preferred = fromRoute || getLastNoteKbId()
  if (preferred) kbId.value = preferred
})

/** 库列表是异步到的：上次选的库可能只读或已删，落到第一个可写的库上 */
watch(writableKbs, (list) => {
  if (!list.length) {
    kbId.value = ''
    return
  }
  const first = list[0]
  if (first && !list.some((item) => item.kb_id === kbId.value)) kbId.value = first.kb_id
})

onBeforeUnmount(() => {
  if (saveTimer) clearTimeout(saveTimer)
  if (body.value.trim()) persist()      // 离开页面（切 tab / 返回）也留一份
})

/* ---------------------------------------------------------------- 工具条 */

async function replaceSelection(replace: (selected: string) => string, fallback = ''): Promise<void> {
  const el = textareaRef.value
  const current = body.value
  if (!el) {
    body.value = current + (fallback || replace(''))
    return
  }
  const start = el.selectionStart
  const end = el.selectionEnd
  const selected = current.slice(start, end)
  const inserted = replace(selected || fallback)
  body.value = current.slice(0, start) + inserted + current.slice(end)
  await nextTick()
  el.focus()
  const caret = selected ? start + inserted.length : start + inserted.length
  el.setSelectionRange(caret, caret)
}

function wrapInline(marker: string): void {
  void replaceSelection((sel) => `${marker}${sel || '文字'}${marker}`, '')
}

function insertBlock(text: string): void {
  const head = body.value && !body.value.endsWith('\n\n') ? (body.value.endsWith('\n') ? '\n' : '\n\n') : ''
  void replaceSelection(() => `${head}${text}\n`, '')
}

function linePrefix(prefix: string): void {
  void replaceSelection((sel) => {
    const text = sel || '一行'
    return text.split('\n').map((line) => `${prefix}${line}`).join('\n')
  })
}

function insertDate(): void {
  const now = new Date()
  const pad = (value: number) => String(value).padStart(2, '0')
  insertBlock(`## ${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}`)
}

const TEMPLATES: Record<string, { label: string; text: string }> = {
  meeting: {
    label: '会议记录',
    text: [
      '## 会议主题',
      '',
      '- 时间：',
      '- 参与人：',
      '',
      '## 结论',
      '',
      '1. ',
      '',
      '## 待定问题',
      '',
      '- ',
    ].join('\n'),
  },
  qa: {
    label: '问题 → 结论',
    text: ['### 问题', '', '问：', '', '### 结论', '', '答：', '', '### 依据', '', '- '].join('\n'),
  },
  course: {
    label: '课程笔记',
    text: ['## 章节', '', '### 要点', '', '- ', '', '### 例题', '', '```', '', '```', '', '### 疑问', '', '- '].join('\n'),
  },
  table: {
    label: '插表格',
    text: ['| 项目 | 说明 | 备注 |', '| --- | --- | --- |', '|  |  |  |'].join('\n'),
  },
}

function useTemplate(key: string): void {
  const template = TEMPLATES[key]
  if (!template) return
  insertBlock(template.text)
}

/* ---------------------------------------------------------------- 入库 */

/** 文件名只用安全字符：扩展名固定 .md，标题里的路径分隔符全部削掉。
 *  服务端也会再 sanitize 一遍，这里只是别让下载名难看到没法看。 */
function buildFileName(): string {
  const base = (title.value || body.value.split('\n').find((line) => line.trim()) || '随手记')
    .replace(/^#+\s*/, '')
    .replace(/[\\/:*?"<>|[\]\n\r\t]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 60)
  return `${base || '随手记'}.md`
}

/** 上传接口是立刻返回 pending 的，解析在后台任务里跑。
 *  所以入库之后要自己盯到终态，否则用户点了按钮只看到"已提交"，
 *  失败的原因（乱码闸门/解析异常）永远留在文档页里没人说 —— 这里轮询到 indexed/failed 为止。 */
async function waitUntilSettled(id: string): Promise<DocumentResponse | null> {
  for (let i = 0; i < 20; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1500))
    try {
      const detail = await docApi.detail(id)
      if (detail.status === 'indexed' || detail.status === 'failed' || detail.status === 'stored') {
        return detail
      }
    } catch {
      return null       // 详情都读不到就别再耗了（多半是网络或会话过期）
    }
  }
  return null
}

const submit = useMutation({
  mutationFn: () => {
    const file = new File([body.value], buildFileName(), { type: 'text/markdown' })
    return docApi.upload(kbId.value, file, title.value.trim() || undefined)
  },
  onSuccess: async (data) => {
    lastResult.value = data
    message.success(`已入库：${data.title}`)
    clearNoteDraft()
    restored.value = false
    const inputTitle = title.value
    const inputBody = body.value
    title.value = ''
    body.value = ''
    void queryClient.invalidateQueries({ queryKey: ['kbs'] })
    void queryClient.invalidateQueries({ queryKey: ['docs', data.kb_id] })

    // 盯着它跑到终态；失败了就把原因摊开，并给出"清除这条"的去处（文档页有全部清除）
    const settled = await waitUntilSettled(data.id)
    if (!settled) return
    lastResult.value = settled
    if (settled.status === 'indexed') {
      message.success(`已入库：${settled.chunk_count ?? 0} 块，现在可以被检索了`)
      return
    }
    if (settled.status === 'failed') {
      dialog.error({
        title: `入库失败：${settled.title}`,
        content: settled.error_msg || '后端没给出失败原因',
        positiveText: '去文档页清除',
        negativeText: '恢复草稿重改',
        onPositiveClick: () => goDocuments(),
        onNegativeClick: () => {
          title.value = inputTitle
          body.value = inputBody
        },
      })
      return
    }
    if (settled.status === 'stored') {
      message.info('这篇被存下了但没解析（状态 stored），去文档页点重新解析')
    }
  },
  onError: (error) => {
    if (error instanceof ApiError) {
      // 409 = 同一个库里已有 sha256 完全相同的一份，说人话比甩后端原文有用
      const friendly = error.status === 409 ? '这个知识库里已经有一模一样的内容了（判重按文件内容算，改点东西再存）' : error.message
      message.error(friendly)
      return
    }
    message.error('入库失败，请检查后端是否在跑')
  },
})

function submitNote(): void {
  if (!kbId.value) {
    message.warning('先选一个能写的知识库')
    return
  }
  if (!body.value.trim()) {
    message.warning('正文是空的，空文件后端会直接拒收')
    return
  }
  if (bytes.value > SOFT_WARN_BYTES) {
    message.warning(`这篇 ${formatBytes(bytes.value)}，纯文本一般用不到这么大，确认后再点一次`)
    return
  }
  submit.mutate()
}

function onKeydown(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
    event.preventDefault()
    if (canSubmit.value && !submit.isPending.value) submitNote()
  }
}

function clearAll(): void {
  dialog.warning({
    title: '清空这篇草稿',
    content: '正文和标题都会被清掉（本地草稿一起删）。确定？',
    positiveText: '清空',
    negativeText: '取消',
    onPositiveClick: () => {
      title.value = ''
      body.value = ''
      savedAt.value = null
      restored.value = false
      clearNoteDraft()
    },
  })
}

function goDocuments(): void {
  const kb = lastResult.value?.kb_id ?? kbId.value
  if (kb) void router.push({ name: 'documents', params: { kbId: kb } })
}
</script>

<template>
  <div class="kb-page note" @keydown="onKeydown">
    <div v-if="kbs.isPending.value" class="kb-row" style="justify-content: center; padding: 32px 0">
      <NSpin size="small" />
    </div>

    <NEmpty
      v-else-if="!writableKbs.length"
      description="你还没有能写入的知识库"
      class="note__empty"
    >
      <template #extra>
        <NButton size="small" @click="router.push({ name: 'kb' })">去建一个</NButton>
      </template>
    </NEmpty>

    <template v-else>
      <div class="kb-card note__head">
        <label class="note__label">存进哪个库</label>
        <select v-model="kbId" class="note__select" :disabled="submit.isPending.value">
          <option v-for="item in writableKbs" :key="item.kb_id" :value="item.kb_id">
            {{ item.name }}（{{ item.document_count }} 篇 · 每块约 {{ item.chunk_size }} 字）
          </option>
        </select>
        <input v-model="title" class="note__title" placeholder="标题（可留空，正文第一行会当名字）" maxlength="120" />
      </div>

      <div class="kb-card note__editor">
        <div class="note__tools">
          <button class="note__tool" type="button" @click="linePrefix('# ')">H</button>
          <button class="note__tool" type="button" @click="linePrefix('- ')">• 列表</button>
          <button class="note__tool" type="button" @click="linePrefix('- [ ] ')">待办</button>
          <button class="note__tool" type="button" @click="wrapInline('**')">B</button>
          <button class="note__tool" type="button" @click="wrapInline('`')">代码</button>
          <button class="note__tool" type="button" @click="insertBlock('```\n\n```')">代码块</button>
          <button class="note__tool" type="button" @click="insertDate()">日期</button>
          <button
            class="note__tool"
            type="button"
            :class="{ 'is-on': showPreview }"
            @click="showPreview = !showPreview"
          >{{ showPreview ? '回到编辑' : '预览' }}</button>
        </div>

        <div class="note__templates">
          <button
            v-for="(item, key) in TEMPLATES"
            :key="key"
            class="note__tool note__tool--ghost"
            type="button"
            :disabled="submit.isPending.value"
            @click="useTemplate(String(key))"
          >+ {{ item.label }}</button>
        </div>

        <textarea
          v-if="!showPreview"
          ref="textareaRef"
          v-model="body"
          class="note__body"
          placeholder="直接写 Markdown：# 标题、- 列表、| 表格 |、``` 代码块 &#10;手机上 Ctrl/Cmd + Enter 或下面的按钮一键入库"
          spellcheck="false"
          autocomplete="off"
        ></textarea>

        <div v-else class="note__preview kb-markdown">
          <MarkdownBlock v-if="body.trim()" :content="body" />
          <p v-else class="kb-muted">还没有内容可以预览</p>
        </div>

        <div class="note__meta">
          <span>{{ charCount }} 字 · 约 {{ estimatedChunks }} 块</span>
          <span v-if="savedAt" class="kb-muted">草稿已存 {{ new Date(savedAt).toLocaleTimeString() }}</span>
        </div>
      </div>

      <NAlert v-if="restored && body" type="info" :bordered="false" class="note__restored">
        恢复了上次的草稿（本地存的）。入库成功后会自动清掉。
      </NAlert>

      <div v-if="lastResult" class="kb-card note__result">
        <div class="kb-row">
          <NTag size="small" :bordered="false">{{ lastResult.title }}</NTag>
          <NTag size="small" type="success" :bordered="false">{{ lastResult.status === 'indexed' ? '已入库' : '已提交，正在后台解析' }}</NTag>
        </div>
        <div class="kb-muted">
          {{ formatBytes(lastResult.file_size) }}<template v-if="lastResult.chunk_count"> · {{ lastResult.chunk_count }} 块</template>
          <template v-if="lastResult.status === 'pending'"> · 稍后到文档页看状态，解析是后台任务</template>
        </div>
        <div class="kb-row" style="margin-top: 8px">
          <NButton size="tiny" quaternary @click="goDocuments">去看它</NButton>
          <NButton size="tiny" quaternary @click="lastResult = null">写下一篇</NButton>
        </div>
      </div>

      <div class="kb-row note__actions">
        <NButton type="primary" block :loading="submit.isPending.value" :disabled="!canSubmit" @click="submitNote">
          入库
        </NButton>
        <NButton size="small" quaternary :disabled="!body && !title" @click="clearAll">清空</NButton>
      </div>

      <p class="kb-muted note__tip">
        写完就是一篇普通的 Markdown 文档：走和上传一样的链路（切块 → 向量化 → 可被检索），
        落盘文件名就是文档 id（<code>data/用户/库/文档id.md</code>），之后在文档页能预览、重新解析或删除。
      </p>
    </template>
  </div>
</template>

<style scoped>
.note {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.note__empty {
  padding-top: 12vh;
}

.note__head {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.note__label {
  font-size: 12px;
  color: var(--kb-muted);
}

.note__select,
.note__title {
  width: 100%;
  font-size: 15px;
  padding: 8px 10px;
  border: 1px solid var(--kb-border);
  border-radius: 8px;
  background: var(--kb-bg, #fff);
  color: inherit;
}

.note__title {
  font-weight: 600;
}

.note__select:focus,
.note__title:focus {
  outline: 2px solid rgba(24, 160, 88, 0.35);
}

.note__editor {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.note__tools,
.note__templates {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.note__tool {
  font-size: 13px;
  padding: 4px 10px;
  border: 1px solid var(--kb-border);
  border-radius: 999px;
  background: transparent;
  color: inherit;
}

.note__tool.is-on {
  border-color: #18a058;
  color: #18a058;
}

.note__tool--ghost {
  border-style: dashed;
}

.note__tool:disabled {
  opacity: 0.5;
}

.note__body {
  width: 100%;
  min-height: 46vh;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 14px;
  line-height: 1.7;
  padding: 10px;
  border: 1px solid var(--kb-border);
  border-radius: 8px;
  background: transparent;
  color: inherit;
  resize: vertical;
}

.note__body:focus {
  outline: 2px solid rgba(24, 160, 88, 0.35);
}

.note__preview {
  min-height: 46vh;
  padding: 4px 2px;
}

.note__meta {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--kb-muted);
}

.note__restored {
  margin: 0;
}

.note__result {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.note__actions {
  align-items: center;
}

.note__tip {
  margin: 0;
  line-height: 1.6;
}
</style>
