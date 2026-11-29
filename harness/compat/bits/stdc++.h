// GCC <bits/stdc++.h> replacement for Apple clang (used only when GNU g++ is absent on macOS).
#pragma once
#include <cassert>
#include <cctype>
#include <cerrno>
#include <cfloat>
#include <climits>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <algorithm>
#include <array>
#include <bitset>
#include <chrono>
#include <complex>
#include <deque>
#include <exception>
#include <functional>
#include <iomanip>
#include <ios>
#include <iosfwd>
#include <iostream>
#include <istream>
#include <iterator>
#include <limits>
#include <list>
#include <map>
#include <memory>
#include <new>
#include <numeric>
#include <optional>
#include <ostream>
#include <queue>
#include <random>
#include <ratio>
#include <set>
#include <sstream>
#include <stack>
#include <stdexcept>
#include <string>
#include <string_view>
#include <tuple>
#include <type_traits>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <valarray>
#include <variant>
#include <vector>

// libstdc++ extension used by contest sources, including in C++17 mode.
namespace std {
template<class T, enable_if_t<is_integral_v<T> && !is_same_v<T, bool>, int> = 0>
constexpr T __bit_width(T value) noexcept {
    using U = make_unsigned_t<T>;
    U bits = static_cast<U>(value);
    T width = 0;
    while (bits != 0) {
        ++width;
        bits >>= 1;
    }
    return width;
}
}
