/**
 * 应用更新检查 — 单例 store (useSyncExternalStore)。
 *
 * 侧栏左下角版本号徽标与 设置→系统 的「检查更新」共用同一状态与网络请求。
 * 静默检查结果按天缓存 localStorage (GitHub 未认证 API 限额 60 次/时):
 * 同一版本 24h 内只发一次真实请求; 手动检查 (force) 绕过缓存立即刷新。
 * 检查失败不落缓存, 下次启动仍会重试, 但单次会话只静默检查一次。
 * 使用期间每小时静默复检一次 (silent+force): 新版本发布后最长 1 小时亮 NEW;
 * 复检失败不打掉已亮的 found 状态。
 */
import { useCallback, useEffect, useSyncExternalStore } from 'react'
import { useVersion } from '@/lib/useSharedQueries'
import { ApiError, request } from './api'

// 检查更新的目标仓库 (Release 清单来源) — 仓库已由 tickflow-stock-panel 改名,
// 用当前名可少依赖一次 GitHub 的改名重定向
const UPDATE_REPO = 'shy3130/tick-stock-panel'
const CACHE_KEY = 'update_check_cache'
const CACHE_TTL_MS = 24 * 60 * 60 * 1000
/** 外部 GitHub 请求超时: 有界等待, 失败通过 checkForUpdate 的 catch 静默置 error。 */
const UPDATE_FETCH_TIMEOUT_MS = 15_000

export type UpdateStatus = 'idle' | 'checking' | 'latest' | 'found' | 'error'

export interface UpdateInfo {
  latest: string
  url: string
}

interface UpdateState {
  status: UpdateStatus
  info: UpdateInfo | null
  checkedAt: number
}

let state: UpdateState = { status: 'idle', info: null, checkedAt: 0 }
const listeners = new Set<() => void>()

function setState(next: Partial<UpdateState>): void {
  state = { ...state, ...next }
  listeners.forEach((fn) => fn())
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}

export function getUpdateState(): UpdateState {
  return state
}

/** 语义版本比较: a<b → -1, 相等 → 0, a>b → 1; 无法解析按 0.0.0 处理 */
export function compareVersion(a: string, b: string): number {
  const parse = (v: string) =>
    (v.trim().replace(/^v/i, '').match(/\d+/g) ?? []).slice(0, 3).map(Number)
  const pa = parse(a)
  const pb = parse(b)
  for (let i = 0; i < 3; i++) {
    const d = (pa[i] ?? 0) - (pb[i] ?? 0)
    if (d !== 0) return Math.sign(d)
  }
  return 0
}

interface CacheBlob {
  current: string
  latest: string
  url: string
  found: boolean
  checkedAt: number
}

function readCache(): CacheBlob | null {
  try {
    const raw = localStorage.getItem(CACHE_KEY)
    if (!raw) return null
    const v = JSON.parse(raw) as Partial<CacheBlob>
    if (
      typeof v.current !== 'string' ||
      typeof v.latest !== 'string' ||
      typeof v.url !== 'string' ||
      typeof v.found !== 'boolean' ||
      typeof v.checkedAt !== 'number'
    ) {
      return null
    }
    return v as CacheBlob
  } catch {
    return null
  }
}

function writeCache(blob: CacheBlob): void {
  try {
    localStorage.setItem(CACHE_KEY, JSON.stringify(blob))
  } catch {
    // 隐私模式/存储满: 只影响下次启动多一次请求, 可忽略
  }
}

// 优先 api.github.com (官方带 CORS, 浏览器可直连; 未认证限额 60 次/时);
// latest.json 清单 (release.yml 产物) 作兜底 — API 限流或字段变动时仍可取到版本号。
async function fetchLatest(): Promise<UpdateInfo> {
  let latest = ''
  let url = `https://github.com/${UPDATE_REPO}/releases/latest`
  try {
    // quiet: 外部版本检查失败不得弹全局错误 toast (状态由 store 的 error/静默降级表达)。
    const rel = await request<{ tag_name?: string; html_url?: string }>(
      `https://api.github.com/repos/${UPDATE_REPO}/releases/latest`,
      { cache: 'no-store', quiet: true, timeoutMs: UPDATE_FETCH_TIMEOUT_MS },
    )
    latest = String(rel.tag_name ?? '')
    url = rel.html_url || url
  } catch (err) {
    // GitHub API 非 2xx (如限流) 仍回退 latest.json; 网络层异常/超时直接交给外层 catch 置 error。
    if (!(err instanceof ApiError && err.status > 0)) throw err
  }
  if (!latest) {
    const manifest = await request<{ tag?: string; notes_url?: string }>(
      `https://github.com/${UPDATE_REPO}/releases/latest/download/latest.json`,
      { cache: 'no-store', quiet: true, timeoutMs: UPDATE_FETCH_TIMEOUT_MS },
    )
    latest = String(manifest.tag ?? '')
    url = manifest.notes_url || url
  }
  if (!latest) throw new Error('no release info')
  return { latest, url }
}

let inFlight = false

export async function checkForUpdate(
  current: string,
  opts: { force?: boolean; silent?: boolean } = {},
): Promise<void> {
  const cur = current.trim()
  if (!cur || inFlight) return
  if (!opts.force) {
    const c = readCache()
    if (c && c.current === cur && Date.now() - c.checkedAt < CACHE_TTL_MS) {
      setState({
        status: c.found ? 'found' : 'latest',
        info: { latest: c.latest, url: c.url },
        checkedAt: c.checkedAt,
      })
      return
    }
  }
  inFlight = true
  if (!opts.silent) setState({ status: 'checking' })
  const checkedAt = Date.now()
  try {
    const info = await fetchLatest()
    const found = compareVersion(cur, info.latest) < 0
    setState({ status: found ? 'found' : 'latest', info, checkedAt })
    writeCache({ current: cur, latest: info.latest, url: info.url, found, checkedAt })
  } catch {
    // 不落缓存: 下次启动重试 (静默检查每次会话最多一次, 不会打爆限额)。
    // 每小时复检 (silent) 失败时若已亮 NEW, 保留 found 不降级为 error。
    if (!(opts.silent && state.status === 'found')) {
      setState({ status: 'error', checkedAt })
    }
  } finally {
    inFlight = false
  }
}

let silentStarted = false
let hourlyStarted = false

/** 每小时静默复检间隔 (ms)。 */
const HOURLY_MS = 60 * 60 * 1000

/**
 * 侧栏与设置页共用的更新检查 hook。
 * 版本号就绪后自动做一次静默检查 (每次会话最多一次);
 * 此后每小时静默复检 (silent+force 绕过 24h 缓存, 捕捉使用期间发布的新版本);
 * `check` 为手动入口, 绕过缓存立即刷新。
 */
export function useUpdateCheck(): {
  status: UpdateStatus
  info: UpdateInfo | null
  checkedAt: number
  check: () => void
} {
  const s = useSyncExternalStore(subscribe, getUpdateState)
  const { data: versionData } = useVersion()
  const current = (versionData?.version ?? '').trim()
  useEffect(() => {
    if (!current || silentStarted) return
    silentStarted = true
    void checkForUpdate(current)
  }, [current])
  // 每小时复检: 模块级单例 (Layout 常驻持有; 多消费者不重复起定时器)
  useEffect(() => {
    if (!current || hourlyStarted) return
    hourlyStarted = true
    const id = setInterval(() => {
      void checkForUpdate(current, { force: true, silent: true })
    }, HOURLY_MS)
    return () => clearInterval(id)
  }, [current])
  const check = useCallback(() => {
    void checkForUpdate(current, { force: true })
  }, [current])
  return { status: s.status, info: s.info, checkedAt: s.checkedAt, check }
}
