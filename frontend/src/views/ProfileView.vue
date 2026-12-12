<script setup lang="ts">
import { useQuery } from '@tanstack/vue-query'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput, NTag, useDialog, useMessage } from 'naive-ui'
import { ref } from 'vue'
import { useRouter } from 'vue-router'

import { authApi, healthApi, qqApi } from '@/api/endpoints'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const router = useRouter()
const message = useMessage()
const dialog = useDialog()

const username = ref('')
const email = ref('')
const editing = ref(false)
const oldPassword = ref('')
const newPassword = ref('')
const changing = ref(false)

const health = useQuery({
  queryKey: ['health'],
  queryFn: healthApi.check,
  staleTime: 10_000,
})

// ---------------- QQ 机器人 ----------------
// 这个面板存在的理由：机器人回的那句「去网页获取绑定码」必须真有地方可去，
// 否则整条车道在真机上就断在这里（后端接口早就有了，缺的是入口）。
const qq = useQuery({ queryKey: ['qq-status'], queryFn: qqApi.status, staleTime: 10_000 })
const bindCode = ref<{ code: string; how_to_use: string; expires_at: string } | null>(null)
const issuing = ref(false)
const unbinding = ref('')

async function loadQq(): Promise<void> {
  await qq.refetch()
}

async function issueCode(): Promise<void> {
  issuing.value = true
  try {
    const data = await qqApi.bindCode()
    bindCode.value = { code: data.code, how_to_use: data.how_to_use, expires_at: data.expires_at }
    message.success(`已生成，${Math.round(data.expires_in / 60)} 分钟内发给机器人`)
    await qq.refetch()
  } catch (error) {
    message.error(error instanceof ApiError ? error.message : '生成失败')
  } finally {
    issuing.value = false
  }
}

async function copyBind(): Promise<void> {
  const text = bindCode.value?.how_to_use
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    message.success('已复制，去 QQ 里粘贴发送')
  } catch {
    message.info(`剪贴板不可用，请手动发送：${text}`)
  }
}

/**
 * 解绑。话必须听后端的，不许自己写死"已解绑"：
 * 白名单自动登记那行删了下轮会重建，码绑的那行删了号若仍在白名单照样能读库 ——
 * 后端把真相写在 msg 里，前端原样显示。
 */
async function unbind(id: string): Promise<void> {
  unbinding.value = id
  try {
    const envelope = await qqApi.unbind(id)
    // 级别按"解完还能不能问"分：还能问就别报绿，那是谎报安全状态
    const text = envelope.msg || '已删除这条绑定'
    if (envelope.data?.still_allowed) message.warning(text)
    else message.success(text)
    await qq.refetch()
  } catch (error) {
    message.error(error instanceof ApiError ? error.message : '解绑失败')
  } finally {
    unbinding.value = ''
  }
}

const toggling = ref(false)

/** 手动起/停长连接（后端要求管理员）。失败原因在 msg 里，直接显示 */
async function toggleGateway(start: boolean): Promise<void> {
  toggling.value = true
  try {
    const envelope = start ? await qqApi.gatewayStart() : await qqApi.gatewayStop()
    message.success(envelope.msg || (start ? '已发起连接' : '已停止'))
    await qq.refetch()
  } catch (error) {
    message.error(error instanceof ApiError ? error.message : '操作失败')
  } finally {
    toggling.value = false
  }
}

function seenText(value: string | null): string {
  if (!value) return '从没说过话'
  const time = new Date(value)
  return Number.isNaN(time.getTime()) ? value : time.toLocaleString()
}

async function saveProfile(): Promise<void> {
  try {
    const payload: { username?: string; email?: string } = {}
    if (username.value) payload.username = username.value
    if (email.value) payload.email = email.value
    if (!Object.keys(payload).length) {
      message.info('没有要更新的内容')
      return
    }
    auth.user = await authApi.update(payload)
    message.success('已保存')
    editing.value = false
    username.value = ''
    email.value = ''
  } catch (error) {
    message.error(error instanceof ApiError ? error.message : '保存失败')
  }
}

async function changePassword(): Promise<void> {
  if (newPassword.value.length < 8) {
    message.warning('新密码至少 8 位')
    return
  }
  changing.value = true
  try {
    await authApi.resetPassword(oldPassword.value, newPassword.value)
    message.success('密码已修改，需要重新登录')
    auth.logout()
    await router.replace({ name: 'login' })
  } catch (error) {
    message.error(error instanceof ApiError ? error.message : '修改失败')
  } finally {
    changing.value = false
  }
}

function deleteAccount(): void {
  // 注销是破坏性动作：先二次确认，密码由用户当场输入，前端不缓存
  dialog.error({
    title: '注销账号',
    content: '注销会删掉你的知识库、文档与对话记录，且不可恢复。确定继续？',
    positiveText: '确定注销',
    negativeText: '取消',
    onPositiveClick: async () => {
      const password = window.prompt('请输入当前密码以确认')
      if (!password) return
      try {
        await authApi.remove(password)
        message.success('账号已注销')
        auth.logout(false)
        await router.replace({ name: 'login' })
      } catch (error) {
        message.error(error instanceof ApiError ? error.message : '注销失败')
      }
    },
  })
}
</script>

<template>
  <div class="kb-page kb-stack">
    <NCard size="small" :bordered="false">
      <div class="kb-stack">
        <div>
          <strong>{{ auth.user?.username ?? '—' }}</strong>
          <span class="kb-muted">（{{ auth.user?.role === 'admin' ? '管理员' : '普通用户' }}）</span>
        </div>
        <div class="kb-muted">{{ auth.user?.email }}</div>
      </div>
    </NCard>

    <NCard title="账号资料" size="small" :bordered="false">
      <template #header-extra>
        <NButton size="small" text @click="editing = !editing">{{ editing ? '取消' : '编辑' }}</NButton>
      </template>
      <div v-if="!editing" class="kb-muted">
        上次登录：{{ auth.user?.last_login_at ? new Date(auth.user.last_login_at).toLocaleString() : '—' }}
      </div>
      <NForm v-else layout="vertical" @submit.prevent="saveProfile">
        <NFormItem label="用户名">
          <NInput v-model:value="username" :placeholder="auth.user?.username" />
        </NFormItem>
        <NFormItem label="邮箱">
          <NInput v-model:value="email" :placeholder="auth.user?.email" />
        </NFormItem>
        <NButton type="primary" @click="saveProfile">保存</NButton>
      </NForm>
    </NCard>

    <NCard title="修改密码" size="small" :bordered="false">
      <NForm layout="vertical" @submit.prevent="changePassword">
        <NFormItem label="原密码">
          <NInput v-model:value="oldPassword" type="password" show-password-on="click" />
        </NFormItem>
        <NFormItem label="新密码">
          <NInput v-model:value="newPassword" type="password" show-password-on="click" placeholder="至少 8 位" />
        </NFormItem>
        <NButton type="primary" :loading="changing" @click="changePassword">修改并退出所有设备</NButton>
      </NForm>
      <p class="kb-muted">改密后所有已登录端的 token 立即失效（后端会吊销全部 token）。</p>
    </NCard>

    <NCard title="后端状态" size="small" :bordered="false">
      <div class="kb-row">
        <NButton size="small" :loading="health.isFetching.value" @click="health.refetch()">重新探测</NButton>
        <span :class="health.data.value?.ok ? 'ok' : 'bad'">
          {{ health.data.value ? (health.data.value.ok ? '可连通' : '异常') : '未探测' }}
          <template v-if="health.data.value?.status">（HTTP {{ health.data.value.status }}）</template>
        </span>
      </div>
      <p class="kb-muted">
        连不上通常是后端没起或地址不对；手机上请把 VITE_API_BASE 指向电脑的局域网地址。
      </p>
    </NCard>

    <NCard title="QQ 机器人" size="small" :bordered="false">
      <div class="kb-stack">
        <div class="kb-row">
          <NTag size="small" :type="qq.data.value?.connected ? 'success' : qq.data.value?.running ? 'warning' : 'default'">
            {{ qq.data.value?.connected ? '长连接已就绪' : qq.data.value?.running ? '已启动未就绪' : '未连接' }}
          </NTag>
          <NTag v-if="qq.data.value?.discovery" size="small" type="error">发现模式开着</NTag>
          <NButton size="small" :loading="qq.isFetching.value" @click="loadQq">刷新</NButton>
          <template v-if="auth.user?.role === 'admin'">
            <NButton
              v-if="!qq.data.value?.running"
              size="small"
              :loading="toggling"
              @click="toggleGateway(true)"
            >
              拉起长连接
            </NButton>
            <NButton v-else size="small" quaternary type="warning" :loading="toggling" @click="toggleGateway(false)">
              停止长连接
            </NButton>
          </template>
          <span class="kb-muted">
            收到 {{ qq.data.value?.received ?? 0 }} / 已答 {{ qq.data.value?.answered ?? 0 }} /
            拒绝 {{ qq.data.value?.rejected ?? 0 }}
          </span>
        </div>

        <NAlert v-if="qq.data.value?.discovery" type="error" :bordered="false" size="small">
          发现模式开着：任何加了这个机器人的人都会收到自己的 openid。
          拿到 openid 填进 <code>QQ_BOT_ADMIN_IDS</code> 后请把
          <code>QQ_BOT_DISCOVERY</code> 关掉。
        </NAlert>
        <NAlert v-if="qq.data.value?.block_reason" type="info" :bordered="false" size="small">
          {{ qq.data.value.block_reason }}
        </NAlert>
        <NAlert v-else-if="qq.data.value?.lane_block_reason" type="warning" :bordered="false" size="small">
          {{ qq.data.value.lane_block_reason }}
        </NAlert>
        <NAlert v-else-if="qq.data.value?.last_reply_error" type="error" :bordered="false" size="small">
          上次发消息失败：{{ qq.data.value.last_reply_error }}
        </NAlert>

        <div>
          <strong>已绑定的 QQ 号</strong>
          <span class="kb-muted">（openid 只显示头尾，全串不出后端）</span>
        </div>
        <div v-if="!qq.data.value?.bindings?.length" class="kb-muted">还没有绑定过。点下面的「获取绑定码」。</div>
        <div v-for="item in qq.data.value?.bindings ?? []" :key="item.id" class="kb-row">
          <code>{{ item.openid_masked }}</code>
          <NTag size="small" :bordered="false">{{ item.channel }}</NTag>
          <span class="kb-muted">{{ seenText(item.last_seen_at) }}</span>
          <NButton size="small" quaternary type="error" :loading="unbinding === item.id" @click="unbind(item.id)">
            解绑
          </NButton>
        </div>

        <div v-if="bindCode" class="kb-stack">
          <div>
            把这句原样发给机器人：
            <code><strong>{{ bindCode.how_to_use }}</strong></code>
          </div>
          <NButton size="small" @click="copyBind">复制</NButton>
          <p class="kb-muted">
            码只用一次，过期就重新生成（库里存的是哈希，所以这个页面刷新后也不会再显示它）。
          </p>
        </div>
        <NButton v-else type="primary" size="small" :loading="issuing" @click="issueCode">获取绑定码</NButton>

        <p class="kb-muted">
          两道闸各自独立：管理员白名单决定<strong>谁能问</strong>，这里的绑定决定<strong>以谁的身份读库</strong> ——
          机器人只会回答你账号权限范围内的知识库。
        </p>
      </div>
    </NCard>

    <NCard title="危险操作" size="small" :bordered="false">
      <NButton quaternary type="error" @click="deleteAccount">注销账号</NButton>
      <p class="kb-muted">
        退出登录请用右上角「我的 → 退出登录」。注销与退出的区别：注销删数据，退出只吊销当前 token。
      </p>
    </NCard>
  </div>
</template>

<style scoped>
.ok {
  color: #18a058;
}

.bad {
  color: #d03050;
}
</style>
