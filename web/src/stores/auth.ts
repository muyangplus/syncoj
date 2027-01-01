import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

import { authApi } from '@/api'
import { ApiError, getToken, setSessionRenewer, setToken } from '@/api/client'
import type { Credentials } from '@/api/auth'
import { randomToken } from '@/api/seal'

/** 记住的设备的凭据：长期有效，只在加密后的登录请求里发出去。 */
const DEVICE_KEY = 'syncoj.device'

function readDevice(): string | null {
  try {
    return window.localStorage.getItem(DEVICE_KEY)
  } catch {
    return null
  }
}

function writeDevice(token: string | null): void {
  try {
    if (token) window.localStorage.setItem(DEVICE_KEY, token)
    else window.localStorage.removeItem(DEVICE_KEY)
  } catch {
    /* 隐私模式：这次照样登录，只是记不住 */
  }
}

/**
 * 登录状态。
 *
 * token 存 localStorage；勾了「记住这台设备」时另存一枚设备凭据，会话过期后凭它自动换新。
 * **不在前端做权限判断** —— 前端只负责"有没有 token"，真正的授权一律由服务端
 * 决定；前端藏起来的按钮不构成任何安全保证。
 */
export const useAuthStore = defineStore('auth', () => {
  const username = ref<string | null>(null)
  // 是否已经尝试过恢复会话。路由守卫要等它，否则刷新页面会被误判成未登录
  const resolved = ref(false)

  const isAuthenticated = computed(() => username.value !== null)

  async function enter(credentials: Credentials): Promise<void> {
    const result = await authApi.login(credentials)
    setToken(result.token)
    username.value = result.username
    resolved.value = true
  }

  async function login(user: string, password: string, remember: boolean): Promise<void> {
    const device = remember ? randomToken() : undefined
    await enter({ username: user, password, remember_token: device })
    writeDevice(device ?? null)
  }

  /** 服务端电脑上 `algogauge-server login` 打开的一次性链接。 */
  const loginWithTicket = (ticket: string) => enter({ ticket })

  let renewing: Promise<boolean> | null = null
  /** 用记住的设备换一个新会话。同时来几次只发一次。 */
  function renew(): Promise<boolean> {
    renewing ??= (async () => {
      const device = readDevice()
      if (!device) return false
      try {
        await enter({ device_token: device })
        return true
      } catch (error) {
        // 服务端明确不认了才忘掉；断网、正在重启时留着
        if (error instanceof ApiError && error.status === 401) {
          writeDevice(null)
          return false
        }
        throw error
      } finally {
        renewing = null
      }
    })()
    return renewing
  }
  setSessionRenewer(renew)

  async function logout(): Promise<void> {
    try {
      await authApi.logout()
    } catch {
      // 服务端会话可能已经失效，本地照样要清干净
    }
    setToken(null)
    writeDevice(null)
    username.value = null
  }

  /** 页面刷新后用已存的 token 确认身份是否仍然有效。 */
  async function restore(): Promise<void> {
    if (resolved.value) return
    try {
      if (!getToken() && !(await renew())) {
        resolved.value = true
        return
      }
      const info = await authApi.me()
      username.value = info.username
      resolved.value = true
    } catch (error) {
      username.value = null
      // 只有服务端明确说无效才丢掉 token；断网、服务端正在重启时留着，下次导航再确认
      if (error instanceof ApiError && error.status === 401) {
        setToken(null)
        resolved.value = true
      }
    }
  }

  /** 被 401 踢下线时调用（token 已被 client 清掉）。 */
  function clear(): void {
    username.value = null
  }

  return { username, resolved, isAuthenticated, login, loginWithTicket, logout, restore, clear }
})
