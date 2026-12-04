const imageTypes = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'] as const
type ImageMime = typeof imageTypes[number]

export const attachmentLimit = 6
export const attachmentAccept = [...imageTypes, '.md', '.txt', '.csv', '.json', '.log'].join(',')
const textExtensions = /\.(md|txt|csv|json|log)$/i

type Attachment = { id: string; name: string }
export type ImageAttachment = Attachment & { kind: 'image'; mimeType: ImageMime; url: string }
export type ChatAttachment = ImageAttachment | (Attachment & { kind: 'text'; text: string })

export async function readAttachment(file: File): Promise<ChatAttachment> {
  const attachment = { id: crypto.randomUUID(), name: file.name || '截图.png' }
  const mimeType = imageTypes.find(type => type === file.type)
  if (mimeType) {
    if (!file.size || file.size > 4 * 1024 * 1024) throw new Error(`${attachment.name} 需要是 4 MiB 以内的非空图片。`)
    const url = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(String(reader.result))
      reader.onerror = () => reject(new Error(`无法读取 ${attachment.name}。`))
      reader.readAsDataURL(file)
    })
    return { ...attachment, kind: 'image', mimeType, url }
  }
  if (!textExtensions.test(file.name)) throw new Error(`不支持 ${attachment.name}。可添加图片或 MD、TXT、CSV、JSON、LOG 文本。`)
  if (file.size > 64 * 1024) throw new Error(`${attachment.name} 超过 64 KiB。`)
  try {
    const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
    return { ...attachment, kind: 'text', text }
  } catch {
    throw new Error(`无法按 UTF-8 读取 ${attachment.name}。`)
  }
}

export function attachmentContent(prompt: string, attachments: ChatAttachment[] = []) {
  const documents = attachments.flatMap(file => file.kind === 'text' ? [{ name: file.name, text: file.text }] : [])
  const text = documents.length ? `${prompt}\n\n附件（JSON）\n${JSON.stringify(documents)}` : prompt
  const images = attachments.filter((file): file is ImageAttachment => file.kind === 'image')
  return { text, images }
}
