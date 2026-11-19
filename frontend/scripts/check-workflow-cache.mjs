import assert from 'node:assert/strict'
import vm from 'node:vm'
import { build } from 'esbuild'
import { fileURLToPath } from 'node:url'
const calls = []
let session = 1
const bundle = await build({
  entryPoints: [fileURLToPath(new URL('../src/api/workflow.ts', import.meta.url))],
  bundle: true, write: false, format: 'iife', globalName: 'workflow', platform: 'browser',
  plugins: [{ name: 'http-fixture', setup(builder) {
    builder.onResolve({filter:/^\.\/client$/}, () => ({path:'client', namespace:'fixture'}))
    builder.onLoad({filter:/.*/, namespace:'fixture'}, () => ({contents:'export class ApiError extends Error { constructor(status,message){super(message);this.status=status} };export const request = fixtureRequest; export const apiSessionGeneration = fixtureSession;'}))
  } }],
})
const context = vm.createContext({ structuredClone, Date,
  fixtureSession: () => session,
  fixtureRequest: path => new Promise((resolve,reject) => calls.push({path,resolve,reject})),
})
vm.runInContext(bundle.outputFiles[0].text, context)
const api = context.workflow.workflowApi
const first = api.get(32), concurrent = api.get(32)
assert.equal(calls.length, 1, 'concurrent headers share one request')
calls[0].resolve({ patient_name: 'Synthetic', cards: [{enabled:true}] })
const [a,b] = await Promise.all([first,concurrent])
a.cards[0].enabled = false
assert.equal(b.cards[0].enabled, true, 'callers cannot mutate each other or the stored snapshot')
assert.equal(api.peek(32).cards[0].enabled, true)
const old = api.get(32), forced = api.get(32,true)
assert.equal(calls.length,3)
calls[2].resolve({ patient_name:'Updated', cards:[] }); await forced
calls[1].resolve({ patient_name:'Old', cards:[] }); await old
assert.equal(api.peek(32).patient_name,'Updated','older responses cannot overwrite refreshed status')
const leaving = api.get(32)
session++
assert.equal(api.peek(32),undefined,'session changes discard the previous account workflow')
calls[3].resolve({patient_name:'Expired',cards:[]});await assert.rejects(leaving, error => error.status === 401)
assert.equal(api.peek(32),undefined,'a late request from the previous session cannot restore patient data')
console.log('PASS: workflow request sharing, immediate snapshots, forced-refresh races and authenticated-session isolation.')
