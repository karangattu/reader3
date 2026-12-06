import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
const syncPdfjs = require('../scripts/sync-pdfjs.cjs');

test('bundled PDF.js and its worker extract book text offline', async () => {
    const directory = mkdtempSync(join(tmpdir(), 'reader3-pdfjs-'));
    try {
        syncPdfjs(directory);
        const pdfjs = await import(pathToFileURL(join(directory, 'pdf.min.mjs')).href);
        const { version } = require('pdfjs-dist/package.json');
        assert.equal(pdfjs.version, version);
        const vm = require('node:vm');
        const legacyContext = vm.createContext();
        vm.runInContext('Promise.withResolvers = undefined', legacyContext);
        vm.runInContext(readFileSync(join(directory, 'polyfills.js'), 'utf8'), legacyContext);
        assert.equal(vm.runInContext('typeof Promise.withResolvers', legacyContext), 'function');
        assert.equal(vm.runInContext('typeof ReadableStream.prototype[Symbol.asyncIterator]', legacyContext), 'function');
        pdfjs.GlobalWorkerOptions.workerSrc = pathToFileURL(join(directory, 'pdf.worker.bootstrap.mjs')).href;
        const loading = pdfjs.getDocument({
            data: new Uint8Array(readFileSync(new URL('./fixtures/copy.pdf', import.meta.url))),
            isEvalSupported: false,
            useSystemFonts: true,
        });
        const doc = await loading.promise;
        try {
            assert.equal(doc.numPages, 1);
            const page = await doc.getPage(1);
            const content = await page.getTextContent();
            assert.equal(content.items.map(item => item.str).join(''), 'Reader3 offline copy test');
        } finally {
            await loading.destroy();
        }
    } finally {
        rmSync(directory, { recursive: true, force: true });
    }
});

// Evaluate the actual TSX templates first: raw source inspection misses escapes
// that become literal newlines when React Native creates the WebView HTML.
function loadTemplate(screen, variable) {
    const ts = require('typescript');
    const source = readFileSync(new URL(`../src/screens/${screen}.tsx`, import.meta.url), 'utf8');
    const file = ts.createSourceFile('screen.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    let expression;
    function visit(node) {
        if (ts.isVariableDeclaration(node) && node.name.getText(file) === variable) {
            expression = node.initializer.getText(file);
        }
        ts.forEachChild(node, visit);
    }
    visit(file);
    assert.ok(expression, `Missing ${variable}`);
    return expression;
}

async function templateContext(extra = {}) {
    const { PDFJS_BOOTSTRAP, PDFJS_DOCUMENT_OPTIONS } = await import('../src/utils/pdfjsBootstrap.ts');
    const { sanitizePdfUri } = await import('../src/utils/pdfHelpers.ts');
    return {
        book: { uri: 'file:///books/copy.pdf' },
        insets: { bottom: 0 },
        sanitizePdfUri,
        PDFJS_BOOTSTRAP,
        PDFJS_DOCUMENT_OPTIONS,
        ...extra,
    };
}

async function renderTemplate(screen, variable, extra = {}) {
    const vm = require('node:vm');
    const expression = loadTemplate(screen, variable);
    return vm.runInNewContext(
        variable === 'getPdfViewerHTML' ? `(${expression})()` : expression,
        await templateContext(extra),
    );
}

function mainScript(html) {
    const scripts = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)];
    assert.ok(scripts.length >= 1);
    return scripts[scripts.length - 1][1];
}

for (const [screen, variable] of [
    ['PDFReaderScreen', 'getPdfViewerHTML'],
    ['LibraryScreen', 'PDF_COVER_EXTRACTOR_HTML'],
]) {
    test(`${screen} produces valid inline JavaScript`, async () => {
        const vm = require('node:vm');
        const html = await renderTemplate(screen, variable);
        const scripts = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)];
        assert.ok(scripts.length >= 2);
        for (const [, script] of scripts) new vm.Script(script);
    });
}

function fakeCoverDocument() {
    let destroyed = 0;
    const doc = {
        getPage: async () => ({
            getViewport: ({ scale }) => ({ width: 100 * scale, height: 141 * scale }),
            render: () => ({ promise: Promise.resolve() }),
        }),
        destroy: async () => { destroyed++; },
    };
    return { doc, destroyed: () => destroyed };
}

async function coverContext(overrides = {}) {
    const vm = require('node:vm');
    const posted = [];
    const context = vm.createContext({
        atob,
        Uint8Array,
        Promise,
        JSON,
        Math,
        console,
        setTimeout,
        clearTimeout,
        window: {
            pdfjsReady: Promise.resolve(),
            ReactNativeWebView: { postMessage: message => posted.push(JSON.parse(message)) },
        },
        document: {
            createElement: () => ({
                width: 0,
                height: 0,
                getContext: () => ({}),
                toDataURL: () => 'data:image/jpeg;base64,AA==',
            }),
        },
        XMLHttpRequest: function () {
            this.status = 200;
            this.open = () => {};
            this.send = () => {
                this.response = new Uint8Array([1, 2, 3]).buffer;
                this.onload();
            };
        },
        pdfjsLib: { getDocument: () => ({ promise: Promise.resolve(fakeCoverDocument().doc) }) },
        ...overrides,
    });
    vm.runInContext(mainScript(await renderTemplate('LibraryScreen', 'PDF_COVER_EXTRACTOR_HTML')), context);
    return { vm, context, posted };
}

test('LibraryScreen cover extraction destroys the pdf.js document', async () => {
    const { doc, destroyed } = fakeCoverDocument();
    const { vm, context, posted } = await coverContext({
        pdfjsLib: { getDocument: () => ({ promise: Promise.resolve(doc) }) },
    });

    await vm.runInContext('window.extractCover("book-1", "file:///book.pdf")', context);

    assert.equal(destroyed(), 1);
    assert.equal(posted.at(-1).type, 'pdfCover');
    assert.equal(posted.at(-1).id, 'book-1');
});

test('LibraryScreen cover extraction reports pdf.js failures', async () => {
    const { vm, context, posted } = await coverContext({
        pdfjsLib: { getDocument: () => ({ promise: Promise.reject(new Error('broken pdf')) }) },
    });

    await vm.runInContext('window.extractCover("book-2", "file:///broken.pdf")', context);

    assert.equal(posted.at(-1).type, 'pdfCoverError');
    assert.equal(posted.at(-1).id, 'book-2');
    assert.match(posted.at(-1).message, /broken pdf/);
});

test('LibraryScreen cover extraction ignores concurrent requests', async () => {
    const { doc } = fakeCoverDocument();
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    let getDocumentCalls = 0;
    const { vm, context } = await coverContext({
        pdfjsLib: {
            getDocument: () => {
                getDocumentCalls++;
                return { promise: gate };
            },
        },
    });

    const first = vm.runInContext('window.extractCover("book-3", "file:///a.pdf")', context);
    await vm.runInContext('window.extractCover("book-4", "file:///b.pdf")', context);
    release(doc);
    await first;

    assert.equal(getDocumentCalls, 1);
});

test('PDFReaderScreen decodes chunks incrementally and reassembles the PDF bytes', async () => {
    const vm = require('node:vm');
    const html = await renderTemplate('PDFReaderScreen', 'getPdfViewerHTML');
    const posted = [];
    const context = vm.createContext({
        atob,
        Uint8Array,
        Promise,
        JSON,
        Math,
        console,
        setTimeout,
        clearTimeout,
        window: { ReactNativeWebView: { postMessage: message => posted.push(JSON.parse(message)) } },
        document: { getElementById: () => null },
        XMLHttpRequest: function () {
            this.open = () => {};
            this.send = () => this.onerror(new Error('file access blocked'));
        },
    });
    vm.runInContext(mainScript(html), context);
    // Capture the assembled bytes instead of starting a real pdf.js document.
    vm.runInContext('initPdfWithData = function(bytes) { globalThis.__capturedPdf = bytes; };', context);

    const original = new Uint8Array(Array.from({ length: 700 }, (_, index) => index % 256));
    const base64 = Buffer.from(original).toString('base64');
    const chunkSize = 400; // multiple of 4, so every chunk decodes on its own
    const total = Math.ceil(base64.length / chunkSize);
    for (let index = 0; index < total; index++) {
        const chunk = base64.slice(index * chunkSize, (index + 1) * chunkSize);
        vm.runInContext(
            `window.receivePdfChunk(${index}, ${total}, ${JSON.stringify(chunk)})`,
            context,
        );
        if (index === 0) {
            // A duplicate delivery must not corrupt the assembled file.
            vm.runInContext(
                `window.receivePdfChunk(0, ${total}, ${JSON.stringify(chunk)})`,
                context,
            );
        }
    }

    assert.deepEqual(Buffer.from(context.__capturedPdf), Buffer.from(original));
    assert.equal(posted.filter(message => message.type === 'chunkAck').length, total + 1);
    assert.equal(vm.runInContext('decodedChunks.length', context), 0);
    assert.equal(vm.runInContext('decodedLength', context), 0);
    assert.equal(vm.runInContext('receivedChunkCount', context), 0);
});
