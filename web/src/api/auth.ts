/** 登录、注销、当前身份、记住的设备，以及管理端探活。 */

import { ApiError, request } from './client'
import { listPage } from './crud'
import type { ListParams } from './crud'
import { paths } from './endpoints'
import { seal } from './seal'
import type { AdminHealth, AdminInfo, DeviceOut, LoginKeyOut, LoginResponse, SimpleAck } from './types'

export type { AdminHealth }

/** 加密登录的三种凭据，给一种。 */
export type Credentials =
  | { username: string; password: string; remember_token?: string }
  | { device_token: string }
  | { ticket: string }

export interface PasswordChange {
  new_password: string
  current_password?: string
  sign_out_others: boolean
}

/** 加密后再发。页面开太久、服务端重启过，临时密钥会换掉：重取一把再发一次。 */
async function postSealed<T>(path: string, payload: unknown, anonymous: boolean): Promise<T> {
  for (let retried = false; ; retried = true) {
    const key = await request<LoginKeyOut>(paths.loginKey(), { anonymous: true })
    try {
      return await request<T>(path, { method: 'POST', body: seal(key, payload), anonymous })
    } catch (error) {
      if (retried || !(error instanceof ApiError) || error.code !== 'login_key_expired') throw error
    }
  }
}

export const authApi = {
  login: (credentials: Credentials) =>
    postSealed<LoginResponse>(paths.loginSealed(), credentials, true),

  logout: () => request<SimpleAck>(paths.logout(), { method: 'POST' }),

  me: () => request<AdminInfo>(paths.me()),

  changePassword: (payload: PasswordChange) =>
    postSealed<SimpleAck>(paths.password(), payload, false),

  devices: (params: ListParams = {}, signal?: AbortSignal) =>
    listPage<DeviceOut>(paths.devices(), params, signal),

  removeDevice: (id: number) => request<SimpleAck>(paths.device(id), { method: 'DELETE' }),

  /**
   * 管理端健康检查（要登录）。
   *
   * 用它而不是 `/healthz`：那个是匿名的探活接口，只回答"进程还在不在"；
   * 这个还会回机器数量，概览页的状态卡片要的就是它。
   */
  health: () =>
    request<AdminHealth>(paths.health()),
}
