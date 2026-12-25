export interface SessionSharedKbItem {
  kb_id: string
  name: string
  description: string
  docs_count: number
  linked: boolean
}

export interface SessionKnowledgeOverride {
  addedSharedKbIds: string[]
  removedSharedKbIds: string[]
  includePrivateKb: boolean
}

export interface ActiveSessionKbEntry {
  kb_id: string
  name: string
  docs_count: number
  linked: boolean // true = bot default mounted; false = temporarily added in this session
}

export const DEFAULT_SESSION_KB_OVERRIDE: SessionKnowledgeOverride = {
  addedSharedKbIds: [],
  removedSharedKbIds: [],
  includePrivateKb: true,
}

export function resolveEffectiveSharedKbs(
  allSharedKbs: SessionSharedKbItem[],
  override: SessionKnowledgeOverride,
): ActiveSessionKbEntry[] {
  const removed = new Set(override.removedSharedKbIds)
  const added = new Set(override.addedSharedKbIds)
  const defaults = allSharedKbs
    .filter((kb) => kb.linked && !removed.has(kb.kb_id))
    .map((kb) => ({
      kb_id: kb.kb_id,
      name: kb.name,
      docs_count: kb.docs_count,
      linked: true,
    }))
  const temporaries = allSharedKbs
    .filter((kb) => !kb.linked && added.has(kb.kb_id))
    .map((kb) => ({
      kb_id: kb.kb_id,
      name: kb.name,
      docs_count: kb.docs_count,
      linked: false,
    }))
  return [...defaults, ...temporaries]
}

export function toggleSessionSharedKb(
  allSharedKbs: SessionSharedKbItem[],
  override: SessionKnowledgeOverride,
  kbId: string,
): SessionKnowledgeOverride {
  const target = allSharedKbs.find((kb) => kb.kb_id === kbId)
  if (!target) return override
  const added = new Set(override.addedSharedKbIds)
  const removed = new Set(override.removedSharedKbIds)
  if (target.linked) {
    added.delete(kbId)
    if (removed.has(kbId)) {
      removed.delete(kbId)
    } else {
      removed.add(kbId)
    }
  } else {
    removed.delete(kbId)
    if (added.has(kbId)) {
      added.delete(kbId)
    } else {
      added.add(kbId)
    }
  }
  return {
    ...override,
    addedSharedKbIds: Array.from(added),
    removedSharedKbIds: Array.from(removed),
  }
}

export function clearAllSessionKnowledge(
  allSharedKbs: SessionSharedKbItem[],
): SessionKnowledgeOverride {
  return {
    addedSharedKbIds: [],
    removedSharedKbIds: allSharedKbs.filter((kb) => kb.linked).map((kb) => kb.kb_id),
    includePrivateKb: false,
  }
}

function sameIdSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false
  const setA = new Set(a)
  if (setA.size !== b.length) return false
  for (const id of b) {
    if (!setA.has(id)) return false
  }
  return true
}

export function hasSessionKnowledgeOverride(
  allSharedKbs: SessionSharedKbItem[],
  override: SessionKnowledgeOverride,
  enabledPrivateDocsCount: number,
): boolean {
  const defaultLinkedIds = allSharedKbs.filter((kb) => kb.linked).map((kb) => kb.kb_id)
  const effectiveIds = resolveEffectiveSharedKbs(allSharedKbs, override).map((kb) => kb.kb_id)
  const sharedChanged = !sameIdSet(defaultLinkedIds, effectiveIds)
  const privateChanged = !override.includePrivateKb && enabledPrivateDocsCount > 0
  return sharedChanged || privateChanged
}

export function buildChatKnowledgePayload(
  allSharedKbs: SessionSharedKbItem[],
  override: SessionKnowledgeOverride,
): { selected_shared_kb_ids?: string[]; include_private_kb?: boolean } {
  const defaultLinkedIds = allSharedKbs.filter((kb) => kb.linked).map((kb) => kb.kb_id)
  const effectiveIds = resolveEffectiveSharedKbs(allSharedKbs, override).map((kb) => kb.kb_id)
  const payload: { selected_shared_kb_ids?: string[]; include_private_kb?: boolean } = {}
  if (!sameIdSet(defaultLinkedIds, effectiveIds)) {
    payload.selected_shared_kb_ids = effectiveIds
  }
  if (!override.includePrivateKb) {
    payload.include_private_kb = false
  }
  return payload
}
