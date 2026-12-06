export interface PdfChunkSenderState {
    total: number;
    nextIndex: number;
    inFlight: number;
    acknowledged: Set<number>;
}

/** Creates the state for sending PDF chunks over the WebView bridge. */
export function createPdfChunkSender(total: number): PdfChunkSenderState {
    return {
        total: Math.max(0, Math.floor(total)),
        nextIndex: 0,
        inFlight: 0,
        acknowledged: new Set<number>(),
    };
}

/**
 * Reserves up to `windowSize` chunk indices for sending. Each reserved index
 * stays in flight until the WebView acknowledges it.
 */
export function takeChunksToSend(
    state: PdfChunkSenderState,
    windowSize: number,
): number[] {
    const indices: number[] = [];
    const limit = Math.max(1, windowSize);
    while (state.inFlight < limit && state.nextIndex < state.total) {
        indices.push(state.nextIndex);
        state.nextIndex += 1;
        state.inFlight += 1;
    }
    return indices;
}

/**
 * Releases one in-flight slot. Unknown and duplicate acknowledgements are
 * ignored so a late message cannot corrupt the window.
 */
export function acknowledgePdfChunk(
    state: PdfChunkSenderState,
    index: number,
): boolean {
    if (index < 0 || index >= state.total) return false;
    if (state.acknowledged.has(index)) return false;
    state.acknowledged.add(index);
    state.inFlight = Math.max(0, state.inFlight - 1);
    return true;
}

export function isPdfChunkSendComplete(state: PdfChunkSenderState): boolean {
    return state.total === 0 || state.acknowledged.size >= state.total;
}
