-- MoneyMoney export extension: writes the selected transactions as JSON
-- for the "MoneyMoney Cospend" helper app (moneymoney-cospend).
-- Install: copy this file into
-- ~/Library/Containers/com.moneymoney-app.retail/Data/Library/Application Support/MoneyMoney/Extensions

-- The file content is JSON, but the extension is "mmcospend": MoneyMoney opens
-- the exported temp file with the app that owns its extension, and only
-- MoneyMoney Cospend claims "mmcospend". With "json" the file went to the
-- default JSON editor. Raise version on every change, or installed copies stay old.

Exporter{
  version = 1.01,
  format = "Cospend (JSON)",
  fileExtension = "mmcospend",
  description = "Selected transactions as JSON for Nextcloud Cospend",
  bundleIdentifier = "com.creativytool.moneymoney-cospend",
}

-- JSON encoding. MoneyMoney's Lua has no JSON library. Strings stay UTF-8;
-- only quote, backslash and control characters are escaped.

local shortEscapes = {
  ['"'] = '\\"', ['\\'] = '\\\\', ['\b'] = '\\b', ['\f'] = '\\f',
  ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t',
}

local function jsonString(value)
  if value == nil then
    return '""'
  end
  local s = tostring(value)
  s = s:gsub('[%c"\\]', function(c)
    return shortEscapes[c] or string.format("\\u%04x", c:byte())
  end)
  return '"' .. s .. '"'
end

-- Numbers: the fewest decimals that read back as the same value, so
-- -12.34 stays "-12.34" (not "-12.3399999999"). No exponent up to 20
-- decimals. NaN and infinity have no JSON form and become null.
local function jsonNumber(value)
  if type(value) ~= "number" or value ~= value or value == math.huge or value == -math.huge then
    return "null"
  end
  local s
  for decimals = 0, 20 do
    s = string.format("%." .. decimals .. "f", value)
    if tonumber(s) == value then
      break
    end
    s = nil
  end
  s = s or string.format("%.17g", value)
  if s == "-0" then
    s = "0"
  end
  return s
end

local function jsonInteger(value)
  if type(value) ~= "number" or value ~= value or value == math.huge or value == -math.huge then
    return "null"
  end
  return string.format("%.0f", math.floor(value))
end

local function jsonBool(value)
  return value and "true" or "false"
end

local function encodeTransaction(account, t)
  return "{" ..
    '"id":' .. jsonInteger(t.id) ..
    ',"accountName":' .. jsonString(account and account.name) ..
    ',"accountIban":' .. jsonString(account and account.iban) ..
    ',"bookingDate":' .. jsonInteger(t.bookingDate) ..
    ',"valueDate":' .. jsonInteger(t.valueDate) ..
    ',"name":' .. jsonString(t.name) ..
    ',"purpose":' .. jsonString(t.purpose) ..
    ',"amount":' .. jsonNumber(t.amount) ..
    ',"currency":' .. jsonString(t.currency) ..
    ',"category":' .. jsonString(t.category) ..
    ',"comment":' .. jsonString(t.comment) ..
    ',"booked":' .. jsonBool(t.booked) ..
    "}"
end

-- Streaming state: the array opens in WriteHeader, every row after the
-- first gets a leading comma, WriteTail closes the array and the object.
local rowsWritten = 0

function WriteHeader(account, startDate, endDate, transactionCount)
  rowsWritten = 0
  assert(io.write(
    '{"format":"moneymoney-cospend","formatVersion":1',
    ',"exportedAt":', jsonString(os.date("!%Y-%m-%dT%H:%M:%SZ")),
    ',"transactions":['
  ))
end

function WriteTransactions(account, transactions)
  for _, t in ipairs(transactions) do
    if rowsWritten > 0 then
      assert(io.write(","))
    end
    assert(io.write("\n", encodeTransaction(account, t)))
    rowsWritten = rowsWritten + 1
  end
end

function WriteTail(account)
  assert(io.write("\n]}\n"))
end
