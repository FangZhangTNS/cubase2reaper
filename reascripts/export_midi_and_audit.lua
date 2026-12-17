-- export_midi_and_audit.lua
-- Executed via: reaper.exe -newinst -nosplash "<project.rpp>" "export_midi_and_audit.lua"
-- Env vars:
--   C2R_AUDIT_OUT_JSON   : path to write structured project audit JSON
--   C2R_AUDIT_OUT_MID    : optional path to write headless SMF Type 1 MIDI export (zero dialog)
--   C2R_DO_RENDER        : "1" to run Action 42230 (Full-speed Offline render)
--   C2R_PRELOAD_WAIT_SEC : optional non-blocking defer wait (seconds) before rendering async samplers
--   C2R_QUIT_AFTER       : "1" to exit REAPER cleanly after writing outputs

local function json_escape(s)
  s = tostring(s or "")
  s = s:gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("\n", "\\n"):gsub("\r", "\\r"):gsub("\t", "\\t")
  return '"' .. s .. '"'
end

local B64_ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
local function base64_encode(data)
  if not data or #data == 0 then return "" end
  local out = {}
  local len = #data
  for i = 1, len, 3 do
    local b1 = string.byte(data, i) or 0
    local b2 = string.byte(data, i + 1)
    local b3 = string.byte(data, i + 2)
    local n = (b1 << 16) | ((b2 or 0) << 8) | (b3 or 0)
    out[#out + 1] = string.sub(B64_ALPHA, ((n >> 18) & 0x3F) + 1, ((n >> 18) & 0x3F) + 1)
    out[#out + 1] = string.sub(B64_ALPHA, ((n >> 12) & 0x3F) + 1, ((n >> 12) & 0x3F) + 1)
    if b2 then
      out[#out + 1] = string.sub(B64_ALPHA, ((n >> 6) & 0x3F) + 1, ((n >> 6) & 0x3F) + 1)
    else
      out[#out + 1] = "="
    end
    if b3 then
      out[#out + 1] = string.sub(B64_ALPHA, (n & 0x3F) + 1, (n & 0x3F) + 1)
    else
      out[#out + 1] = "="
    end
  end
  return table.concat(out)
end

local function write_vlq(n)
  if n < 0 then n = 0 end
  local bytes = { n & 0x7F }
  n = n >> 7
  while n > 0 do
    table.insert(bytes, 1, (n & 0x7F) | 0x80)
    n = n >> 7
  end
  return string.char(table.unpack(bytes))
end

local function u16_be(n)
  return string.char((n >> 8) & 0xFF, n & 0xFF)
end

local function u32_be(n)
  return string.char((n >> 24) & 0xFF, (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF)
end

local function build_smf_track(events)
  table.sort(events, function(a, b)
    if a.tick ~= b.tick then return a.tick < b.tick end
    if (a.order or 0) ~= (b.order or 0) then return (a.order or 0) < (b.order or 0) end
    return (a.seq or 0) < (b.seq or 0)
  end)
  local parts = {}
  local last_tick = 0
  for _, ev in ipairs(events) do
    local dt = math.max(0, math.floor(ev.tick + 0.5) - last_tick)
    last_tick = last_tick + dt
    parts[#parts + 1] = write_vlq(dt) .. ev.data
  end
  -- End of track meta event
  parts[#parts + 1] = "\x00\xFF\x2F\x00"
  local body = table.concat(parts)
  return "MTrk" .. u32_be(#body) .. body
end

local function export_midi_headless(out_mid_path, ppq)
  ppq = ppq or 480
  local tracks_bin = {}

  -- Track 0: Tempo & Time Signature map
  local meta_events = {}
  local num_markers = reaper.CountTempoTimeSigMarkers(0)
  if num_markers == 0 then
    local bpm = reaper.Master_GetTempo()
    local mpq = math.floor(60000000 / math.max(1.0, bpm) + 0.5)
    local ts_num, ts_den = reaper.TimeMap_GetTimeSigAtTime(0, 0)
    if not ts_num or ts_num <= 0 then ts_num = 4 end
    if not ts_den or ts_den <= 0 then ts_den = 4 end
    local denom_pow = math.floor(math.log(ts_den) / math.log(2) + 0.5)
    meta_events[#meta_events + 1] = {
      tick = 0, order = 0,
      data = string.char(0xFF, 0x51, 0x03, (mpq >> 16) & 0xFF, (mpq >> 8) & 0xFF, mpq & 0xFF)
    }
    meta_events[#meta_events + 1] = {
      tick = 0, order = 1,
      data = string.char(0xFF, 0x58, 0x04, ts_num & 0xFF, denom_pow & 0xFF, 24, 8)
    }
  else
    local has_tempo_at_zero = false
    local has_ts_at_zero = false
    local last_mpq = nil
    for i = 0, num_markers - 1 do
      local ok, timepos, _, _, bpm, timesig_num, timesig_denom, _ = reaper.GetTempoTimeSigMarker(0, i)
      if ok then
        local qn = reaper.TimeMap2_timeToQN(0, timepos)
        local tick = math.floor(qn * ppq + 0.5)
        if bpm and bpm > 0 then
          local mpq = math.max(1, math.min(16777215, math.floor(60000000 / bpm + 0.5)))
          if tick == 0 then has_tempo_at_zero = true end
          if tick == 0 or mpq ~= last_mpq then
            last_mpq = mpq
            meta_events[#meta_events + 1] = {
              tick = tick, order = 0,
              data = string.char(0xFF, 0x51, 0x03, (mpq >> 16) & 0xFF, (mpq >> 8) & 0xFF, mpq & 0xFF)
            }
          end
        end
        if timesig_num and timesig_num > 0 and timesig_denom and timesig_denom > 0 then
          if tick == 0 then has_ts_at_zero = true end
          local denom_pow = math.floor(math.log(timesig_denom) / math.log(2) + 0.5)
          meta_events[#meta_events + 1] = {
            tick = tick, order = 1,
            data = string.char(0xFF, 0x58, 0x04, timesig_num & 0xFF, denom_pow & 0xFF, 24, 8)
          }
        end
      end
    end
    if not has_tempo_at_zero then
      local bpm = reaper.Master_GetTempo()
      local mpq = math.max(1, math.min(16777215, math.floor(60000000 / math.max(1.0, bpm) + 0.5)))
      meta_events[#meta_events + 1] = {
        tick = 0, order = 0,
        data = string.char(0xFF, 0x51, 0x03, (mpq >> 16) & 0xFF, (mpq >> 8) & 0xFF, mpq & 0xFF)
      }
    end
    if not has_ts_at_zero then
      local ts_num, ts_den = reaper.TimeMap_GetTimeSigAtTime(0, 0)
      if not ts_num or ts_num <= 0 then ts_num = 4 end
      if not ts_den or ts_den <= 0 then ts_den = 4 end
      local denom_pow = math.floor(math.log(ts_den) / math.log(2) + 0.5)
      meta_events[#meta_events + 1] = {
        tick = 0, order = 1,
        data = string.char(0xFF, 0x58, 0x04, ts_num & 0xFF, denom_pow & 0xFF, 24, 8)
      }
    end
  end
  tracks_bin[#tracks_bin + 1] = build_smf_track(meta_events)

  -- Musical tracks
  local num_tracks = reaper.CountTracks(0)
  for ti = 0, num_tracks - 1 do
    local tr = reaper.GetTrack(0, ti)
    local _, tr_name = reaper.GetTrackName(tr)
    local evs = {}
    if tr_name and #tr_name > 0 then
      evs[#evs + 1] = { tick = 0, order = -1, data = "\xFF\x03" .. write_vlq(#tr_name) .. tr_name }
    end

    local n_items = reaper.CountTrackMediaItems(tr)
    local has_midi = false
    local seq_counter = 0
    for ii = 0, n_items - 1 do
      local item = reaper.GetTrackMediaItem(tr, ii)
      local item_muted = reaper.GetMediaItemInfo_Value(item, "B_MUTE")
      local take = (item_muted == 0) and reaper.GetActiveTake(item) or nil
      if take and reaper.TakeIsMIDI(take) then
        local ok_raw, raw_buf = reaper.MIDI_GetAllEvts(take, "")
        if ok_raw and raw_buf and #raw_buf >= 9 then
          local pos = 1
          local ppq_pos = 0
          local parsed_evs = {}
          while pos + 8 <= #raw_buf do
            local offset, flags, msg, next_pos = string.unpack("<i4Bs4", raw_buf, pos)
            ppq_pos = ppq_pos + offset
            pos = next_pos
            parsed_evs[#parsed_evs + 1] = { ppq = ppq_pos, flags = flags, msg = msg }
          end
          -- Drop single REAPER All-Notes-Off terminator at item end
          if #parsed_evs > 0 and parsed_evs[#parsed_evs].msg == "\xB0\x7B\x00" then
            table.remove(parsed_evs)
          end
          for _, pev in ipairs(parsed_evs) do
            local muted = ((pev.flags & 2) ~= 0)
            local m = pev.msg
            if not muted and #m >= 2 then
              local b0 = string.byte(m, 1)
              local kind = b0 & 0xF0
              local qn = reaper.MIDI_GetProjQNFromPPQPos(take, pev.ppq)
              local tick = math.floor(qn * ppq + 0.5)
              seq_counter = seq_counter + 1
              if kind == 0x90 and #m >= 3 then
                local vel = string.byte(m, 3)
                local ord = (vel > 0) and 2 or 1
                has_midi = true
                evs[#evs + 1] = { tick = tick, order = ord, seq = seq_counter, data = string.sub(m, 1, 3) }
              elseif kind == 0x80 and #m >= 3 then
                has_midi = true
                evs[#evs + 1] = { tick = tick, order = 1, seq = seq_counter, data = string.sub(m, 1, 3) }
              elseif kind == 0xB0 or kind == 0xE0 or kind == 0xA0 then
                if #m >= 3 then
                  has_midi = true
                  evs[#evs + 1] = { tick = tick, order = 0, seq = seq_counter, data = string.sub(m, 1, 3) }
                end
              elseif kind == 0xC0 or kind == 0xD0 then
                has_midi = true
                evs[#evs + 1] = { tick = tick, order = 0, seq = seq_counter, data = string.sub(m, 1, 2) }
              elseif b0 == 0xF0 and #m >= 2 then
                has_midi = true
                local body = string.sub(m, 2)
                if string.byte(body, #body) ~= 0xF7 then body = body .. "\xF7" end
                evs[#evs + 1] = { tick = tick, order = 0, seq = seq_counter, data = "\xF0" .. write_vlq(#body) .. body }
              end
            end
          end
        end
      end
    end
    if has_midi then
      tracks_bin[#tracks_bin + 1] = build_smf_track(evs)
    end
  end

  local header = "MThd" .. u32_be(6) .. u16_be(1) .. u16_be(#tracks_bin) .. u16_be(ppq)
  local fh = assert(io.open(out_mid_path, "wb"))
  fh:write(header)
  for _, tb in ipairs(tracks_bin) do
    fh:write(tb)
  end
  fh:close()
end

local function run_single_project(out_json, out_mid, do_render, save_staged, preload_wait, on_done)
  local _, proj_fn = reaper.EnumProjects(-1)
  local num_tracks = reaper.CountTracks(0)
  local tracks_json = {}
  local total_items = 0
  local total_notes = 0

  for ti = 0, num_tracks - 1 do
    local tr = reaper.GetTrack(0, ti)
    local _, name = reaper.GetTrackName(tr)
    local vol = reaper.GetMediaTrackInfo_Value(tr, "D_VOL")
    local pan = reaper.GetMediaTrackInfo_Value(tr, "D_PAN")
    local mute = reaper.GetMediaTrackInfo_Value(tr, "B_MUTE")
    local folder_depth = reaper.GetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH")
    local nchan = reaper.GetMediaTrackInfo_Value(tr, "I_NCHAN")
    local mainsend = reaper.GetMediaTrackInfo_Value(tr, "B_MAINSEND")
    local phase_inv = reaper.GetMediaTrackInfo_Value(tr, "B_PHASE")
    local panmode = reaper.GetMediaTrackInfo_Value(tr, "I_PANMODE")
    local n_items = reaper.CountTrackMediaItems(tr)
    total_items = total_items + n_items
    local tr_notes = 0
    local midi_takes = {}
    for ii = 0, n_items - 1 do
      local item = reaper.GetTrackMediaItem(tr, ii)
      local item_muted = reaper.GetMediaItemInfo_Value(item, "B_MUTE") ~= 0
      local take = reaper.GetActiveTake(item)
      if take and reaper.TakeIsMIDI(take) then
        local _, nc, cc_c, syx_c = reaper.MIDI_CountEvts(take)
        tr_notes = tr_notes + nc
        local ok_raw, raw_buf = reaper.MIDI_GetAllEvts(take, "")
        local raw_b64 = (ok_raw and raw_buf) and base64_encode(raw_buf) or ""
        midi_takes[#midi_takes + 1] = string.format(
          '{"item_index":%d,"muted":%s,"note_count":%d,"cc_count":%d,"sysex_count":%d,"raw_events_b64":%s}',
          ii, item_muted and "true" or "false", math.floor(nc), math.floor(cc_c), math.floor(syx_c), json_escape(raw_b64)
        )
      end
    end
    total_notes = total_notes + tr_notes
    local _, expr_ext = reaper.GetSetMediaTrackInfo_String(tr, "P_EXT:RF_EXPRESSION_V1", "", false)

    local fx_cnt = reaper.TrackFX_GetCount(tr)
    local fxs = {}
    local fx_details = {}
    for fi = 0, fx_cnt - 1 do
      local _, fx_name = reaper.TrackFX_GetFXName(tr, fi, "")
      local fx_offline = reaper.TrackFX_GetOffline(tr, fi)
      local fx_nump = reaper.TrackFX_GetNumParams(tr, fi)
      fxs[#fxs + 1] = json_escape(fx_name)
      fx_details[#fx_details + 1] = string.format(
        '{"name":%s,"offline":%s,"num_params":%d}',
        json_escape(fx_name), fx_offline and "true" or "false", math.floor(fx_nump)
      )
    end

    local n_recvs = reaper.GetTrackNumSends(tr, -1)
    local recvs = {}
    for ri = 0, n_recvs - 1 do
      local src_tr = reaper.GetTrackSendInfo_Value(tr, -1, ri, "P_SRCTRACK")
      local src_idx = -1
      if src_tr then
        src_idx = math.floor(reaper.GetMediaTrackInfo_Value(src_tr, "IP_TRACKNUMBER")) - 1
      end
      local r_vol = reaper.GetTrackSendInfo_Value(tr, -1, ri, "D_VOL")
      local r_src_ch = math.floor(reaper.GetTrackSendInfo_Value(tr, -1, ri, "I_SRCCHAN"))
      local r_dst_ch = math.floor(reaper.GetTrackSendInfo_Value(tr, -1, ri, "I_DSTCHAN"))
      local r_midi = math.floor(reaper.GetTrackSendInfo_Value(tr, -1, ri, "I_MIDIFLAGS"))
      local r_mode = math.floor(reaper.GetTrackSendInfo_Value(tr, -1, ri, "I_SENDMODE"))
      recvs[#recvs + 1] = string.format(
        '{"src_idx":%d,"vol":%.6f,"src_chan":%d,"dst_chan":%d,"midi_flags":%d,"mode":%d}',
        src_idx, r_vol, r_src_ch, r_dst_ch, r_midi, r_mode
      )
    end

    local n_envs = reaper.CountTrackEnvelopes(tr)
    local envs = {}
    for ei = 0, n_envs - 1 do
      local env = reaper.GetTrackEnvelope(tr, ei)
      local _, ename = reaper.GetEnvelopeName(env)
      local epts = reaper.CountEnvelopePoints(env)
      envs[#envs + 1] = string.format('{"name":%s,"points":%d}', json_escape(ename), math.floor(epts))
    end

    tracks_json[#tracks_json + 1] = string.format(
      '{"index":%d,"name":%s,"volume":%.6f,"pan":%.6f,"mute":%s,"folder_depth":%d,"nchan":%d,"mainsend":%s,"phase_invert":%s,"panmode":%d,"item_count":%d,"midi_note_count":%d,"expression_ext":%s,"midi_takes":[%s],"fx":[%s],"fx_details":[%s],"receives":[%s],"envelopes":[%s]}',
      ti, json_escape(name), vol, pan, (mute ~= 0) and "true" or "false",
      math.floor(folder_depth), math.floor(nchan), (mainsend ~= 0) and "true" or "false",
      (phase_inv ~= 0) and "true" or "false", math.floor(panmode),
      n_items, tr_notes, json_escape(expr_ext or ""), table.concat(midi_takes, ","),
      table.concat(fxs, ","), table.concat(fx_details, ","),
      table.concat(recvs, ","), table.concat(envs, ",")
    )
  end

  local mid_exported = false
  if out_mid and #out_mid > 0 then
    export_midi_headless(out_mid, 480)
    mid_exported = true
  end

  local function finalize_project()
    local rendered = false
    if do_render then
      -- Action 42230: File: Render project, using the most recent render settings, auto-close render dialog
      reaper.Main_OnCommand(42230, 0)
      rendered = true
    end

    if out_json and #out_json > 0 then
      local payload = string.format(
        '{"ok":true,"project":%s,"reaper_version":%s,"tempo":%.6f,"track_count":%d,"item_count":%d,"midi_note_count":%d,"midi_exported":%s,"rendered":%s,"tracks":[%s]}',
        json_escape(proj_fn),
        json_escape(reaper.GetAppVersion()),
        reaper.Master_GetTempo(),
        num_tracks,
        total_items,
        total_notes,
        mid_exported and "true" or "false",
        rendered and "true" or "false",
        table.concat(tracks_json, ",")
      )
      local fh = assert(io.open(out_json, "wb"))
      fh:write(payload)
      fh:close()
    end

    if save_staged then
      -- Save staged throwaway copy so switching/quitting never prompts 'Save changes?'
      reaper.Main_SaveProject(0, false)
    end

    if on_done then
      on_done()
    end
  end

  local wait_sec = tonumber(preload_wait) or 0
  if do_render and wait_sec > 0 then
    -- Non-blocking defer wait so async-loading samplers (e.g. Ample Sound / Kontakt) finish loading samples
    local start_t = reaper.time_precise()
    local function wait_tick()
      if reaper.time_precise() - start_t < wait_sec then
        reaper.defer(wait_tick)
        return
      end
      finalize_project()
    end
    reaper.defer(wait_tick)
  else
    finalize_project()
  end
end

local function parse_manifest(path)
  local jobs = {}
  local fh = io.open(path, "rb")
  if not fh then return jobs end
  for line in fh:lines() do
    line = line:gsub("\r$", "")
    if #line > 0 then
      local fields = {}
      local start_pos = 1
      while true do
        local tab_pos = string.find(line, "\t", start_pos, true)
        if tab_pos then
          fields[#fields + 1] = string.sub(line, start_pos, tab_pos - 1)
          start_pos = tab_pos + 1
        else
          fields[#fields + 1] = string.sub(line, start_pos)
          break
        end
      end
      jobs[#jobs + 1] = {
        rpp = fields[1] or "",
        out_json = fields[2] or "",
        out_mid = fields[3] or "",
        do_render = (fields[4] == "1"),
        save_staged = (fields[5] ~= "0"),
        preload_wait = tonumber(fields[6]) or 0,
      }
    end
  end
  fh:close()
  return jobs
end

local function finish_session()
  if os.getenv("C2R_QUIT_AFTER") == "1" then
    reaper.Main_OnCommand(40004, 0) -- File: Quit REAPER
  end
end

local function run_batch_step(jobs, idx)
  local job = jobs[idx]
  if not job then
    finish_session()
    return
  end
  reaper.UpdateTimeline()
  run_single_project(job.out_json, job.out_mid, job.do_render, job.save_staged, job.preload_wait, function()
    local next_job = jobs[idx + 1]
    if next_job then
      reaper.Main_openProject("noprompt:" .. next_job.rpp)
      reaper.defer(function()
        run_batch_step(jobs, idx + 1)
      end)
    else
      finish_session()
    end
  end)
end

local function main()
  local manifest = os.getenv("C2R_BATCH_MANIFEST")
  if manifest and #manifest > 0 then
    local jobs = parse_manifest(manifest)
    if #jobs > 0 then
      run_batch_step(jobs, 1)
      return
    end
  end

  local out_json = os.getenv("C2R_AUDIT_OUT_JSON")
  local out_mid = os.getenv("C2R_AUDIT_OUT_MID")
  local do_render = (os.getenv("C2R_DO_RENDER") == "1")
  local save_staged = (os.getenv("C2R_SAVE_BEFORE_QUIT") == "1")
  local preload_wait = tonumber(os.getenv("C2R_PRELOAD_WAIT_SEC")) or 0
  run_single_project(out_json, out_mid, do_render, save_staged, preload_wait, finish_session)
end

-- Defer 1 UI tick + UpdateTimeline so REAPER finishes initializing non-120 BPM TimeMap before reading QN/tempo
reaper.defer(function()
  reaper.UpdateTimeline()
  main()
end)
