/** A ZugaImage gallery picture for an <img> or a CSS background. Those cannot
 *  send the sign-in token, and the gallery only answers the picture's owner, so
 *  the picture is fetched with the token and handed over as an object URL. */
import { apiUrl, getToken, tryRefresh } from '@core/api/client'

const opened = new Map<string, Promise<string>>()

async function open(filename: string): Promise<string> {
  const get = (token: string | null) =>
    fetch(apiUrl(`/api/image/saved/${encodeURIComponent(filename)}`), {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
  let res = await get(getToken())
  if (res.status === 401) {
    const fresh = await tryRefresh()
    if (fresh) res = await get(fresh)
  }
  if (!res.ok) throw new Error(`Picture not available (${res.status})`)
  return URL.createObjectURL(await res.blob())
}

/** Kept for the page's life, so a rotating wallpaper is fetched once. A failure is not kept. */
export function savedPictureUrl(filename: string): Promise<string> {
  let url = opened.get(filename)
  if (!url) {
    url = open(filename)
    opened.set(filename, url)
    url.catch(() => opened.delete(filename))
  }
  return url
}
