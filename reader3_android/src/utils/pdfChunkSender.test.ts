import { test, describe } from 'node:test';
import assert from 'node:assert';
import {
    acknowledgePdfChunk,
    createPdfChunkSender,
    isPdfChunkSendComplete,
    takeChunksToSend,
} from './pdfChunkSender.ts';

describe('pdfChunkSender', () => {
    test('sends no more than the window size', () => {
        const state = createPdfChunkSender(5);
        assert.deepStrictEqual(takeChunksToSend(state, 2), [0, 1]);
        assert.deepStrictEqual(takeChunksToSend(state, 2), []);
        assert.strictEqual(state.inFlight, 2);
    });

    test('refills the window as chunks are acknowledged', () => {
        const state = createPdfChunkSender(5);
        takeChunksToSend(state, 2);
        assert.strictEqual(acknowledgePdfChunk(state, 0), true);
        assert.deepStrictEqual(takeChunksToSend(state, 2), [2]);
        assert.strictEqual(acknowledgePdfChunk(state, 1), true);
        assert.deepStrictEqual(takeChunksToSend(state, 2), [3]);
        assert.strictEqual(acknowledgePdfChunk(state, 2), true);
        assert.deepStrictEqual(takeChunksToSend(state, 2), [4]);
    });

    test('ignores duplicate and unknown acknowledgements', () => {
        const state = createPdfChunkSender(3);
        takeChunksToSend(state, 3);
        assert.strictEqual(acknowledgePdfChunk(state, 1), true);
        assert.strictEqual(acknowledgePdfChunk(state, 1), false);
        assert.strictEqual(acknowledgePdfChunk(state, 9), false);
        assert.strictEqual(state.inFlight, 2);
    });

    test('reports completion only after every chunk is acknowledged', () => {
        const state = createPdfChunkSender(2);
        takeChunksToSend(state, 2);
        assert.strictEqual(isPdfChunkSendComplete(state), false);
        acknowledgePdfChunk(state, 0);
        assert.strictEqual(isPdfChunkSendComplete(state), false);
        acknowledgePdfChunk(state, 1);
        assert.strictEqual(isPdfChunkSendComplete(state), true);
    });

    test('an empty payload is complete immediately', () => {
        assert.strictEqual(isPdfChunkSendComplete(createPdfChunkSender(0)), true);
    });
});
