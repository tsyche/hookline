on run argv
  set {matchBy, target} to {item 1 of argv, item 2 of argv}
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if matchBy is "id" then
            set hit to ((id of s) as string) is target
          else
            set hit to (tty of s) is target
          end if
          if hit then
            repeat with i from 3 to count of argv
              set p to item i of argv
              if p is "R" then
                return contents of s
              else if p is "Y" then
                tell s to write text "" newline yes
              else if (length of p) > 2 then
                tell s to write text (text 3 thru -1 of p) newline no
              end if
            end repeat
            return true
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return false
end run
