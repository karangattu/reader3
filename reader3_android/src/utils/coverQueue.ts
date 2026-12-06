export interface CoverableBook {
    id: string;
    type: 'pdf' | 'epub';
    coverUri?: string;
    coverUnavailable?: boolean;
}

/**
 * Books that still need a cover and are not already waiting in the queue.
 * Books that already have a cover, or that were already checked without a
 * result, are skipped so the library never re-parses them on every focus.
 */
export function selectBooksForCoverExtraction<T extends CoverableBook>(
    books: T[],
    queuedIds: ReadonlySet<string>,
): T[] {
    const selected: T[] = [];
    const seen = new Set(queuedIds);
    for (const book of books) {
        if (book.coverUri || book.coverUnavailable || seen.has(book.id)) continue;
        seen.add(book.id);
        selected.push(book);
    }
    return selected;
}

/**
 * Apply one cover extraction result. A cover found late always wins over an
 * earlier failure, and a failure never erases a cover that already exists.
 */
export function applyCoverResult<T extends CoverableBook>(
    books: T[],
    id: string,
    coverUri: string | null,
): T[] {
    return books.map(book => {
        if (book.id !== id) return book;
        if (coverUri) {
            return { ...book, coverUri, coverUnavailable: undefined };
        }
        if (book.coverUri) return book;
        return { ...book, coverUnavailable: true };
    });
}
