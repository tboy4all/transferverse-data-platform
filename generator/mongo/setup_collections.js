// =====================================================================
// TransferVerse — MongoDB Atlas setup: collections, validators, indexes
//
// Run from the REPO ROOT (safe to re-run):
//   make mongo-setup
//
// The validators are loaded from generator/mongo/validators/*.validator.json,
// the single source of truth.
// =====================================================================

const fs = require('fs')
const d = db.getSiblingDB(process.env.MONGO_DB || 'transferverse')

const load = (name) =>
  JSON.parse(
    fs.readFileSync(
      `generator/mongo/validators/${name}.validator.json`,
      'utf8',
    ),
  )

// runCommand does NOT throw on failure — it returns { ok: 0, errmsg }.
// Without this check the script would print "updated" even when nothing changed.
function check(res, what) {
  if (res.ok !== 1) {
    throw new Error(`${what} FAILED: ${res.errmsg || JSON.stringify(res)}`)
  }
}

function upsertCollection(name) {
  const opts = {
    validator: load(name),
    validationLevel: 'strict',
    validationAction: 'error',
  }
  if (d.getCollectionNames().includes(name)) {
    check(d.runCommand({ collMod: name, ...opts }), `collMod ${name}`)
    print(`updated validator: ${name}`)
  } else {
    check(d.runCommand({ create: name, ...opts }), `create ${name}`)
    print(`created collection: ${name}`)
  }

  // Verify what the server ACTUALLY has, instead of trusting our own print
  const o = d.getCollectionInfos({ name })[0].options
  const ok =
    o.validator &&
    o.validationLevel === 'strict' &&
    o.validationAction === 'error'
  print(
    `  verify ${name}: validator=${!!o.validator} level=${o.validationLevel} action=${o.validationAction} -> ${ok ? 'OK' : 'NOT ENFORCED'}`,
  )
  if (!ok) throw new Error(`validator on ${name} is not enforced`)
}

upsertCollection('transactions')
upsertCollection('app_events')

// Indexes — few on purpose: every index costs space on the 512 MB tier (_id is automatic)
d.transactions.createIndex({ updated_at: 1 }, { name: 'ix_updated_at' }) // incremental extraction
d.transactions.createIndex(
  { reference: 1 },
  { name: 'ux_reference', unique: true },
) // no duplicate payments
d.app_events.createIndex({ received_at: 1 }, { name: 'ix_received_at' }) // incremental extraction

print('indexes ready')
printjson({
  transactions: d.transactions.getIndexes().map((i) => i.name),
  app_events: d.app_events.getIndexes().map((i) => i.name),
})
