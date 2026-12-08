// Runs Python's openadapt.wrap_sdk from this checkout, for the cross-language
// receipt tests. Needs python3 with `cryptography`. Skips when either is
// missing, except under CI, where that fails the test instead.
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

// build/test/python.js -> repository root
const ROOT = fileURLToPath(new URL('../../../../', import.meta.url))
const PYTHON = process.env.PYTHON ?? 'python3'

export function runPython(script: string, input: unknown): unknown {
    const out = spawnSync(PYTHON, ['-c', script], {
        cwd: ROOT,
        input: JSON.stringify(input),
        encoding: 'utf8',
        env: { ...process.env, PYTHONPATH: ROOT, PYTHONIOENCODING: 'utf-8' },
        timeout: 60_000,
    })
    if (out.error) throw out.error
    if (out.status !== 0) throw new Error(`python exited ${out.status}: ${out.stderr.trim().split('\n').pop()}`)
    return JSON.parse(out.stdout)
}

function probe(): string | false {
    try {
        runPython('import json, cryptography, openadapt.wrap_sdk; print(json.dumps(True))', null)
        return false
    } catch (err) {
        if (process.env.CI) throw err
        return `no python3 with cryptography: ${(err as Error).message}`
    }
}

export const pythonSkip: string | false = probe()
