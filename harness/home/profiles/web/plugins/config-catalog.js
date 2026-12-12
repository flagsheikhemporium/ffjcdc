// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
// Shared configuration semantics for the Node bridge: template + local override.
const fs = require('node:fs')
const path = require('node:path')
const yaml = require('yaml')
const CONFIG_DIR = path.resolve(__dirname, '../../../../../config')

function merge(defaults, overrides) {
  const result = { ...defaults }
  for (const [key, value] of Object.entries(overrides)) {
    if (value && typeof value === 'object' && !Array.isArray(value)
        && result[key] && typeof result[key] === 'object' && !Array.isArray(result[key])) {
      result[key] = merge(result[key], value)
    } else result[key] = value
  }
  return result
}

function loadConfig(name, configDir = CONFIG_DIR) {
  if (!/^[A-Za-z0-9_-]+$/.test(name)) throw new Error('Invalid configuration name')
  let result = {}
  for (const suffix of ['.yaml.example', '.yaml']) {
    const filename = path.join(configDir, name + suffix)
    if (!fs.existsSync(filename)) continue
    try {
      const data = yaml.parse(fs.readFileSync(filename, 'utf8')) || {}
      if (typeof data !== 'object' || Array.isArray(data)) throw new Error('Configuration root must be a mapping')
      result = merge(result, data)
    } catch (err) {
      // No credential/config contents in logs; the shipped template remains usable.
      console.warn('Unable to read configuration ' + name + suffix + '; using available defaults')
    }
  }
  return result
}

module.exports = { loadConfig }
