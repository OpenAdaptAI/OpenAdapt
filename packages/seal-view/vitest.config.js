import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vitest/config'

const root = path.dirname(fileURLToPath(import.meta.url))

export default defineConfig({
    // The program map's source, with this package's React (as scripts/build.mjs).
    resolve: {
        alias: {
            '@openadapt/program-graph': path.join(root, '..', 'program-graph', 'src', 'index.ts'),
            react: path.join(root, 'node_modules', 'react'),
            'react-dom': path.join(root, 'node_modules', 'react-dom'),
        },
    },
    test: { environment: 'node', include: ['test/**/*.test.mjs'] },
})
