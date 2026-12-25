/**
 * 登录口令过网前的加密：浏览器这一半。协议与它挡得住、挡不住什么，见服务端
 * `services/login_seal.py`；两边由 `server/tests/test_login_seal.py` 对账。
 *
 * 局域网 HTTP 页面上没有 `crypto.subtle`，所以哈希用纯 JS 的实现，大数用 BigInt。
 */
import { hmac } from '@noble/hashes/hmac'
import { sha256 } from '@noble/hashes/sha2'
import { bytesToHex, concatBytes, hexToBytes, utf8ToBytes } from '@noble/hashes/utils'

/** RFC 3526 第 14 组（2048 位），生成元 2。 */
const PRIME = BigInt(
  '0xFFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74' +
    '020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437' +
    '4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED' +
    'EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05' +
    '98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB' +
    '9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B' +
    'E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718' +
    '3995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF',
)
const PRIME_HEX = 512
const LABEL = 'syncoj-login-v1'

export interface SealKey {
  key_id: string
  public: string
}

export interface SealedBody extends SealKey {
  sealed: string
}

function randomBytes(length: number): Uint8Array {
  return crypto.getRandomValues(new Uint8Array(length))
}

/** 256 位随机串，给「记住这台设备」当凭据。 */
export function randomToken(): string {
  return bytesToHex(randomBytes(32))
}

function power(base: bigint, exponent: bigint): bigint {
  let result = 1n
  let square = base % PRIME
  for (let rest = exponent; rest > 0n; rest >>= 1n) {
    if (rest & 1n) result = (result * square) % PRIME
    square = (square * square) % PRIME
  }
  return result
}

const toHex = (value: bigint) => value.toString(16).padStart(PRIME_HEX, '0')

function prf(key: Uint8Array, ...parts: Uint8Array[]): Uint8Array {
  return hmac(sha256, key, concatBytes(...parts))
}

export function seal(key: SealKey, payload: unknown): SealedBody {
  const secret = BigInt('0x' + randomToken()) | (1n << 255n)
  const publicHex = toHex(power(2n, secret))
  const shared = power(BigInt('0x' + key.public), secret)

  const root = prf(utf8ToBytes(LABEL), hexToBytes(toHex(shared)))
  const context = concatBytes(utf8ToBytes(key.key_id), hexToBytes(publicHex))
  const encKey = prf(root, utf8ToBytes('enc'), context)
  const macKey = prf(root, utf8ToBytes('mac'), context)

  const text = utf8ToBytes(JSON.stringify(payload))
  // 补空格到 256 的倍数，密文长度不透露口令长度
  const body = new Uint8Array(Math.ceil(text.length / 256) * 256).fill(0x20)
  body.set(text)
  const counter = new DataView(new ArrayBuffer(4))
  for (let offset = 0; offset < body.length; offset += 32) {
    counter.setUint32(0, offset / 32)
    const stream = prf(encKey, new Uint8Array(counter.buffer))
    for (let i = 0; i < 32; i += 1) body[offset + i] ^= stream[i]
  }
  return {
    key_id: key.key_id,
    public: publicHex,
    sealed: bytesToHex(concatBytes(body, prf(macKey, body))),
  }
}
