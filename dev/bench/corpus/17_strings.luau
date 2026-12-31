local s = "The quick brown fox"
print(s:upper(), s:len(), #s)
print(s:sub(5, 9), s:find("brown"), s:match("(%a+) fox"))
local words = {}
for w in s:gmatch("%a+") do table.insert(words, w:lower()) end
print(table.concat(words, "|"))
print(string.format("%05.2f|%-5s|%x|%q", 3.14159, "ab", 255, "hi\n"))
print(("x"):rep(3, "-"), s:gsub("o", "0"))
print(string.byte("A"), string.char(72, 105))
