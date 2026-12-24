# Prices with Math::BigFloat, as a Perl shop keeps its money.
use strict;
use warnings;
use Math::BigFloat;

package ValueError { sub new { bless { message => $_[1] }, $_[0] } }

sub fee {
    my ($tier, $amount, $gift) = @_;
    die ValueError->new('no tier') if $tier eq '';
    my $free = $tier eq 'standard' && $amount >= 2;
    my $fee = $free ? Math::BigFloat->new(0) : ($amount * Math::BigFloat->new('0.125'))->bfround(-2, 'even');
    $fee += Math::BigFloat->new('0.50') if $gift;
    return { label => $free ? 'Free' : 'Paid', fee => $fee, insured => $tier eq 'express' ? \1 : \0 };
}

sub total { return $_[0] + 7 }

1;
