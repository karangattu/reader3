import { test, describe } from 'node:test';
import assert from 'node:assert';
import { applyCoverResult, selectBooksForCoverExtraction } from './coverQueue.ts';

type TestBook = { id: string; type: 'pdf' | 'epub'; coverUri?: string; coverUnavailable?: boolean };

describe('coverQueue', () => {
    test('selects only books that still need a cover', () => {
        const books: TestBook[] = [
            { id: 'with-cover', type: 'epub', coverUri: 'file:///cover.jpg' },
            { id: 'already-checked', type: 'pdf', coverUnavailable: true },
            { id: 'queued', type: 'pdf' },
            { id: 'fresh', type: 'epub' },
        ];
        const selected = selectBooksForCoverExtraction(books, new Set(['queued']));
        assert.deepStrictEqual(selected.map(book => book.id), ['fresh']);
    });

    test('does not enqueue the same book twice', () => {
        const books: TestBook[] = [{ id: 'a', type: 'pdf' }];
        assert.strictEqual(selectBooksForCoverExtraction(books, new Set()).length, 1);
        assert.strictEqual(selectBooksForCoverExtraction(books, new Set(['a'])).length, 0);
    });

    test('stores a found cover and clears an earlier failure marker', () => {
        const books: TestBook[] = [{ id: 'a', type: 'pdf', coverUnavailable: true }];
        const updated = applyCoverResult(books, 'a', 'file:///a.jpg');
        assert.strictEqual(updated[0].coverUri, 'file:///a.jpg');
        assert.strictEqual(updated[0].coverUnavailable, undefined);
    });

    test('marks books without a cover so they are not retried', () => {
        const books: TestBook[] = [{ id: 'a', type: 'epub' }];
        const updated = applyCoverResult(books, 'a', null);
        assert.strictEqual(updated[0].coverUnavailable, true);
        assert.strictEqual(updated[0].coverUri, undefined);
    });

    test('a late failure never erases an existing cover', () => {
        const books: TestBook[] = [{ id: 'a', type: 'pdf', coverUri: 'file:///a.jpg' }];
        const updated = applyCoverResult(books, 'a', null);
        assert.strictEqual(updated[0].coverUri, 'file:///a.jpg');
        assert.strictEqual(updated[0].coverUnavailable, undefined);
    });
});
