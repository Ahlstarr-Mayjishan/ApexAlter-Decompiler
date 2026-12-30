local name, n = "world", 42
print(`hello {name}!`)
print(`n={n}, double={n * 2}, nested={`x{n}`}`)
local t = {k = "v"}
print(`table {t.k} {#name} {if n > 40 then "big" else "small"}`)
print(`escaped \{braces\} {1 + 1}`)
