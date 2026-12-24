#include <ostream>
#include <string>

namespace postage {

// An application's own decimal type needs a constructor from text and operator<<.
class Decimal {
    long mills_;

public:
    explicit Decimal(long mills) : mills_(mills) {}
    explicit Decimal(const std::string& text)
        : mills_(std::stol(text) * 1000 + std::stol(text.substr(text.find('.') + 1)) * 100) {}
    long mills() const { return mills_; }

    friend std::ostream& operator<<(std::ostream& out, const Decimal& value) {
        std::string part = std::to_string(1000 + value.mills_ % 1000);
        return out << value.mills_ / 1000 << '.' << part.substr(1, 2);
    }
};

struct Quote {
    std::string band;
    Decimal price;
};

Quote quote(Decimal kilos, bool express) {
    long mills = (express ? 8500 : 3200) + kilos.mills() * 45 / 100, cents = mills / 10, rest = mills % 10;
    if (rest > 5 || (rest == 5 && cents % 2)) cents++;
    return {kilos.mills() > 20000 ? "heavy" : "standard", Decimal(cents * 10)};
}

}  // namespace postage
