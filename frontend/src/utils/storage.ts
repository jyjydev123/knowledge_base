/**
 * token 与少量偏好的唯一存取口。
 *
 * 为什么单独一个文件：手机化（Capacitor）之后 token 必须放原生 Preferences，
 * 放 localStorage 会被系统清缓存直接弄丢（用户莫名掉登录）。到时候**只改这一个文件**，
 * 业务代码和 api/client.ts 一行都不动 —— 这就是它存在的唯一理由。
 */

const TOKEN_KEY = 'kb.access_token'
const USER_KEY = 'kb.last_username'

export function getToken(): string {
  try {
    return localStorage.getItem(TOKEN_KEY) ?? ''
  } catch {
    // 隐私模式 / WebView 禁用 storage 时不能抛：抛了就等于整个应用白屏
    return ''
  }
}

export function setToken(token: string): void {
  try {
    localStorage.setItem(TOKEN_KEY, token)
  } catch {
    /* 存不下就算了，本次会话内存里那份仍然可用 */
  }
}

export function clearToken(): void {
  try {
    localStorage.removeItem(TOKEN_KEY)
  } catch {
    /* 同上 */
  }
}

export function getLastUsername(): string {
  try {
    return localStorage.getItem(USER_KEY) ?? ''
  } catch {
    return ''
  }
}

export function setLastUsername(name: string): void {
  try {
    localStorage.setItem(USER_KEY, name)
  } catch {
    /* 忽略 */
  }
}

/**
 * 「随手记」的草稿与上次选的知识库。
 *
 * 为什么放这里而不是散在视图里：和 token 同一条理由 —— 装进 Capacitor 壳之后要换原生
 * Preferences，只改这一个文件。而且草稿是"丢了用户会真的生气"的那类数据，
 * 读写都必须静默失败（隐私模式里 localStorage 直接抛，不能连累页面白屏）。
 */

const ANSWER_MODE_KEY = 'kb.answer_mode'

const NOTE_DRAFT_KEY = 'kb.note_draft'
const NOTE_KB_KEY = 'kb.note_kb'

/** 上一轮选的回答打法（'auto' 是默认，不存也行，存了下次进来不用重选） */
export function getAnswerMode(): string {
  try {
    return localStorage.getItem(ANSWER_MODE_KEY) ?? 'auto'
  } catch {
    return 'auto'
  }
}

export function setAnswerMode(mode: string): void {
  try {
    localStorage.setItem(ANSWER_MODE_KEY, mode)
  } catch {
    /* 忽略 */
  }
}

export interface NoteDraft {
  title: string
  body: string
  savedAt?: number
}

export function getNoteDraft(): NoteDraft {
  try {
    const raw = localStorage.getItem(NOTE_DRAFT_KEY)
    if (!raw) return { title: '', body: '' }
    const parsed = JSON.parse(raw) as Partial<NoteDraft>
    return { title: String(parsed.title ?? ''), body: String(parsed.body ?? ''), savedAt: Number(parsed.savedAt) || undefined }
  } catch {
    return { title: '', body: '' }
  }
}

export function setNoteDraft(draft: NoteDraft): void {
  try {
    localStorage.setItem(NOTE_DRAFT_KEY, JSON.stringify({ ...draft, savedAt: Date.now() }))
  } catch {
    /* 存不下就算了：草稿是便利，不是承诺 */
  }
}

export function clearNoteDraft(): void {
  try {
    localStorage.removeItem(NOTE_DRAFT_KEY)
  } catch {
    /* 同上 */
  }
}

export function getLastNoteKbId(): string {
  try {
    return localStorage.getItem(NOTE_KB_KEY) ?? ''
  } catch {
    return ''
  }
}

export function setLastNoteKbId(kbId: string): void {
  try {
    localStorage.setItem(NOTE_KB_KEY, kbId)
  } catch {
    /* 同上 */
  }
}
