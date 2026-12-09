local Util = require("../src/shared/Util")

assert(Util.clamp(5, 0, 10) == 5, "inside range")
assert(Util.clamp(-1, 0, 10) == 0, "below range")
assert(Util.clamp(11, 0, 10) == 10, "above range")
print("Util.spec: ok")
