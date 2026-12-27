--- What the scenario scripts share. A script says what it reached on stdout, and the
--- Python test answers by pushing events through bananad.
local M = {}

function M.say(text)
  io.stdout:write(text .. "\n")
  io.stdout:flush()
end

function M.fail(text)
  io.stderr:write("FAIL: " .. text .. "\n")
  vim.cmd("cquit 1")
end

--- Runs the event loop until `condition` holds.
function M.wait_for(what, condition, timeout)
  if not vim.wait(timeout or 5000, condition, 20) then
    M.fail("timed out waiting for " .. what)
  end
end

--- The buffer named `name`, once it exists.
function M.buffer(name)
  M.wait_for(name, function()
    return vim.fn.bufnr(name) ~= -1
  end)
  return vim.fn.bufnr(name)
end

function M.text(buf)
  return table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
end

--- Types `keys` in the current window, as a user would.
function M.press(keys)
  vim.api.nvim_feedkeys(vim.keycode(keys), "x", false)
end

--- Answers every prompt with `choose(prompt, items)`, and says each one on stdout.
function M.answer_prompts(choose)
  vim.ui.select = function(items, opts, done)
    M.say("prompt: " .. opts.prompt)
    done(choose(opts.prompt, items))
  end
end

--- Picks the task `identifier` from the board's picker.
function M.pick(identifier)
  M.answer_prompts(function(_, items)
    for _, item in ipairs(items) do
      if item.identifier == identifier then
        return item
      end
    end
    M.fail(identifier .. " is not on the board")
  end)
  require("buildbananas").board()
end

--- Waits until the chat's window says it is `status`.
function M.chat_status(buf, status)
  M.wait_for("the chat to be " .. status, function()
    local win = vim.fn.bufwinid(buf)
    return win ~= -1 and vim.wo[win].winbar:find(status, 1, true)
  end)
end

return M
