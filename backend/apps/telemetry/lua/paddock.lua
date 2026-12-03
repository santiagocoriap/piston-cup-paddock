-- Paddock script.
--
-- The league server lists this script in its CSP options, with the race code of the
-- championship. AC downloads the script when a driver joins and runs it inside the game: the
-- driver installs nothing and opens nothing. At the end of each lap, the script sends the lap
-- to the Paddock app, also a lap with track cuts. The app takes the lap number and the cuts
-- from the server, not from CSP. The lap counts only when the server collector says that this
-- driver was on the server at that time (docs/plans/ac-integration.md, phase 2). The app keeps
-- the other laps for an admin.
--
-- The app writes its own address into PADDOCK_URL when it gives the script to CSP.

local PADDOCK_URL = '__PADDOCK_URL__'
local SAMPLE_EVERY = 0.05 -- seconds, so 20 samples each second
local MAX_QUEUE = 30 -- laps that wait when the internet is down
local RETRY_AFTER = 15 -- seconds
local VEHICLE_EVERY = 0.2 -- seconds, so 5 samples each second of the tyres, fuel, and suspension
local MAX_VEHICLE = 6000 -- A lap of 20 minutes. A longer lap keeps its first samples only.

local car = ac.getCar(0)
local sim = ac.getSim()
local steamID = ac.getUserSteamID()
local settings = ac.configValues({ raceCode = '' })
local headers = { ['Content-Type'] = 'application/json', ['X-Paddock-Code'] = settings.raceCode }

local samples = {}
local lastSamples = {} -- The samples before the timer last went back.
local vehicle = {}
local lastVehicle = {}
local sinceVehicle = 0
local LAP_END_SLACK = 2000 -- ms between the last sample of a lap and the lap time.
local sinceSample = 0
local lastLapTime = 0
local queue = {}
local sending = false
local retryAt = 0
local status = 'Paddock: conectando'
local label = ''

-- The red flag of an automatic restart. The server collector sends chat messages such as
-- "BANDERA ROJA: reinicio en 10 s. choque entre autos: Driver 04". The script shows a red flag
-- with the countdown. "BANDERA ROJA: reinicio cancelado" and a new session remove it.
local RED_FLAG = 'BANDERA ROJA: '
local redFlagLeft = 0 -- seconds; 0: no red flag
local redFlagCause = ''

local function onChat(message)
  if type(message) ~= 'string' or message:sub(1, #RED_FLAG) ~= RED_FLAG then return end
  local seconds, cause = message:match('reinicio en (%d+) s%. ?(.*)$')
  if seconds then
    redFlagLeft = tonumber(seconds) or 0
    redFlagCause = cause or ''
  elseif message:find('reinicio cancelado', 1, true) then
    redFlagLeft = 0
  end
end

local function setStatus(text)
  status = 'Paddock: ' .. text
end

local function askNow()
  web.get(PADDOCK_URL .. '/api/script/now', headers, function(err, response)
    if (err and err ~= '') or response.status ~= 200 then
      setStatus('sin conexión')
      return
    end
    local now = JSON.parse(response.body) or {}
    label = now.label or ''
    setStatus(label ~= '' and (label .. ' · grabando') or 'grabando')
  end)
end

-- CSP allows two web requests at the same time. The script sends one lap at a time, in order.
local function pump()
  if sending or #queue == 0 or os.preciseClock() < retryAt then return end
  local item = queue[1]
  item.sent_at = os.time()
  sending = true
  web.post(PADDOCK_URL .. '/api/script/laps', headers, JSON.stringify(item), function(err, response)
    sending = false
    if (err and err ~= '') or response.status >= 500 then
      retryAt = os.preciseClock() + RETRY_AFTER
      setStatus('sin conexión, la vuelta espera')
      return
    end
    table.remove(queue, 1)
    if response.status == 200 then
      local answer = JSON.parse(response.body) or {}
      if answer.state == 'rejected' then
        -- The app keeps the lap for an admin. The reason helps the admin.
        local issue = (answer.issues and answer.issues[1]) or ''
        setStatus('esta vuelta no cuenta para la liga' .. (issue ~= '' and (' (' .. issue .. ')') or ''))
      elseif answer.state == 'pending' then
        setStatus('vuelta enviada, espera los datos del servidor')
      else
        local text = 'vuelta ' .. tostring(answer.lap_number or '') .. ' guardada'
        if answer.cuts and answer.cuts > 0 then
          text = text .. ' (' .. tostring(answer.cuts) .. (answer.cuts == 1 and ' corte)' or ' cortes)')
        end
        setStatus((label ~= '' and (label .. ' · ') or '') .. text)
      end
    else
      setStatus('vuelta rechazada (' .. tostring(response.status) .. ')')
    end
  end)
end

local function round(value, digits)
  local scale = 10 ^ digits
  return math.floor((value or 0) * scale + 0.5) / scale
end

-- One row of the second block. The server reads the columns in this order (VEHICLE_CHANNELS).
local function vehicleRow()
  local row = {
    car.lapTimeMs,
    math.floor(car.splinePosition * 100000) / 100000,
    (car.isInPitlane or car.isInPit) and 1 or 0,
    round(car.fuel, 3),
  }
  for _, field in ipairs({ 'tyreCoreTemperature', 'tyreInsideTemperature', 'tyreMiddleTemperature', 'tyreOutsideTemperature' }) do
    for wheel = 0, 3 do row[#row + 1] = round(car.wheels[wheel][field], 1) end
  end
  for wheel = 0, 3 do row[#row + 1] = round(car.wheels[wheel].tyrePressure, 2) end
  for wheel = 0, 3 do row[#row + 1] = round(car.wheels[wheel].tyreWear, 4) end
  for wheel = 0, 3 do row[#row + 1] = round(car.wheels[wheel].ndSlip, 3) end
  for wheel = 0, 3 do row[#row + 1] = round(car.wheels[wheel].suspensionTravel, 4) end
  return row
end

askNow()
if ac.onChatMessage then
  ac.onChatMessage(function(message) onChat(message) end)
end
ac.onSessionStart(function()
  redFlagLeft = 0
  samples = {}
  vehicle = {}
  lastSamples = {}
  lastVehicle = {}
  askNow()
end)

ac.onLapCompleted(0, function(carIndex, lapTime, valid, cuts, lapCount)
  -- Online, this event can come some time after the timer goes back at the line. The samples
  -- of the lap are then in lastSamples, and samples already has the start of the next lap.
  local lap = samples
  local lapVehicle = vehicle
  local last = lastSamples[#lastSamples]
  local late = last ~= nil and math.abs(last[1] - lapTime) <= LAP_END_SLACK
  if late then
    lap = lastSamples
    lapVehicle = lastVehicle
  end
  lastSamples = {}
  lastVehicle = {}
  if #lap > 0 then
    if #queue >= MAX_QUEUE then table.remove(queue, 1) end
    table.insert(queue, {
      steam_id = steamID,
      track = ac.getTrackID(),
      layout = ac.getTrackLayout(),
      car = ac.getCarID(0),
      lap_number = lapCount,
      lap_time_ms = lapTime,
      valid = valid,
      cuts = cuts,
      ended_at = os.time(),
      samples = lap,
      vehicle = lapVehicle,
    })
  end
  if not late then
    samples = {}
    vehicle = {}
    lastLapTime = 0
  end
end)

function script.update(dt)
  if redFlagLeft > 0 then redFlagLeft = math.max(0, redFlagLeft - dt) end
  -- The lap timer runs until the car crosses the line, also through a crash and a pit stop:
  -- that is one long lap. When the timer goes back, AC starts a new lap. If the lap-completed
  -- event comes next, it uses these samples. Otherwise (for example a return to the pits in
  -- practice), the next time that the timer goes back replaces them.
  if car.lapTimeMs + 1000 < lastLapTime then
    lastSamples = samples
    lastVehicle = vehicle
    samples = {}
    vehicle = {}
  end
  lastLapTime = car.lapTimeMs
  sinceSample = sinceSample + dt
  if sinceSample >= SAMPLE_EVERY then
    sinceSample = 0
    samples[#samples + 1] = {
      car.lapTimeMs,
      math.floor(car.splinePosition * 100000) / 100000,
      math.floor(car.speedKmh * 10) / 10,
      math.floor(car.gas * 1000) / 1000,
      math.floor(car.brake * 1000) / 1000,
      math.floor(car.steer * 10) / 10,
      car.gear,
      math.floor(car.rpm),
      math.floor(car.position.x * 100) / 100,
      math.floor(car.position.z * 100) / 100,
      math.floor(car.acceleration.x * 100) / 100,
      math.floor(car.acceleration.z * 100) / 100,
      -- AC gives 1 when the clutch is engaged (pedal up). The app stores the pedal: 1 is pressed.
      math.floor((1 - (car.clutch or 1)) * 1000) / 1000,
    }
  end
  sinceVehicle = sinceVehicle + dt
  if sinceVehicle >= VEHICLE_EVERY then
    sinceVehicle = 0
    if #vehicle < MAX_VEHICLE then
      -- A field that this CSP version does not have must not stop the lap samples.
      local ok, row = pcall(vehicleRow)
      if ok then vehicle[#vehicle + 1] = row end
    end
  end
  pump()
end

local function drawRedFlag()
  local width, height = 560, 132
  local left = (sim.windowWidth - width) / 2
  local top = 80
  ui.drawRectFilled(vec2(left, top), vec2(left + width, top + height), rgbm(0.75, 0, 0, 0.92), 8)
  ui.drawRect(vec2(left, top), vec2(left + width, top + height), rgbm(1, 1, 1, 0.9), 8, nil, 2)
  ui.dwriteDrawText('BANDERA ROJA', 34, vec2(left + 24, top + 12), rgbm(1, 1, 1, 1))
  ui.dwriteDrawText('Reinicio en ' .. tostring(math.ceil(redFlagLeft)) .. ' s', 26,
    vec2(left + 24, top + 56), rgbm(1, 1, 1, 1))
  if redFlagCause ~= '' then
    ui.dwriteDrawText(redFlagCause, 16, vec2(left + 24, top + 96), rgbm(1, 1, 1, 0.85))
  end
end

function script.drawUI()
  ui.dwriteDrawText(status, 13, vec2(16, sim.windowHeight - 28), rgbm(1, 1, 1, 0.6))
  if redFlagLeft > 0 then pcall(drawRedFlag) end
end
