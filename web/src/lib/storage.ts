const CANONICAL_PREFIX = 'nova_studio_'

function key(prefix: string, suffix: string): string {
  return `${prefix}${suffix}`
}

/**
 * Read application-owned browser state from the Nova Studio namespace.
 */
export function readAppStorage(storage: Storage, suffix: string): string | null {
  try {
    return storage.getItem(key(CANONICAL_PREFIX, suffix))
  } catch {
    return null
  }
}

export function writeAppStorage(storage: Storage, suffix: string, value: string): void {
  try {
    storage.setItem(key(CANONICAL_PREFIX, suffix), value)
  } catch {
    // Storage quota or privacy mode errors should not break runtime state updates.
  }
}

export function removeAppStorage(storage: Storage, suffix: string): void {
  try {
    storage.removeItem(key(CANONICAL_PREFIX, suffix))
  } catch {
    // Clearing optional browser state should remain best effort.
  }
}
