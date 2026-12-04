export interface Parameters {
  prompt: string
  width: number
  height: number
  steps: number
  seed: number
}

export interface RecordImage extends Parameters {
  id: string
  created: number
  elapsed: number
  image: Blob
}

const storeName = 'images'
const limit = 50

async function openGallery(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open('prism-image-studio', 1)
    request.onupgradeneeded = () => request.result.createObjectStore(storeName, { keyPath: 'id' })
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error)
  })
}

async function galleryTransaction<T>(mode: IDBTransactionMode, run: (store: IDBObjectStore, result: (value: T) => void) => void) {
  const db = await openGallery()
  try {
    return await new Promise<T>((resolve, reject) => {
      const transaction = db.transaction(storeName, mode)
      let value: T
      transaction.oncomplete = () => resolve(value)
      transaction.onabort = () => reject(transaction.error || new Error('画廊操作已中止'))
      run(transaction.objectStore(storeName), next => { value = next })
    })
  } finally {
    db.close()
  }
}

export function readGallery() {
  return galleryTransaction<RecordImage[]>('readonly', (store, done) => {
    const rows: RecordImage[] = []
    const request = store.openCursor(null, 'prev')
    request.onsuccess = () => {
      const cursor = request.result
      if (!cursor || rows.length === limit) return done(rows)
      rows.push(cursor.value)
      cursor.continue()
    }
  })
}

export function saveImage(image: RecordImage) {
  return galleryTransaction<void>('readwrite', (store, done) => {
    store.put(image)
    const request = store.openCursor(null, 'prev')
    let count = 0
    request.onsuccess = () => {
      const cursor = request.result
      if (!cursor) return done()
      if (++count > limit) cursor.delete()
      cursor.continue()
    }
  })
}

export function deleteImage(id: string) {
  return galleryTransaction<void>('readwrite', (store, done) => {
    store.delete(id)
    done()
  })
}
