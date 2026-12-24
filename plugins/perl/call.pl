# Calls one Perl function for each row of a rule: perl call.pl FILE NAME args
#
# A decimal arrives as a Math::BigFloat, which loses no digit. A function is called in scalar context.
# This is also what `ph plugin new NAME language` copies.
use strict;
use warnings;
use B ();
use Cwd ();
use Fcntl ();
use JSON::PP ();
use Math::BigFloat;
use Scalar::Util qw(blessed reftype);

my $JSON = JSON::PP->new->utf8->allow_nonref->allow_bignum;
my $TEXT = JSON::PP->new->utf8->allow_nonref;

sub text { $TEXT->encode('' . shift) }

sub unsupported {
    my ($what, $why) = @_;
    return '{"$unsupported":' . text("$what: " . substr($why, 0, 200)) . '}';
}

# Before 5.36 Perl cannot tell a number that was printed from a text that was added to something.
sub scalar_value {
    my ($value) = @_;
    return 'null' unless defined $value;
    if (defined &builtin::is_bool) {
        no warnings 'experimental';
        return $value ? 'true' : 'false' if builtin::is_bool($value);
        return text($value) unless builtin::created_as_number($value);
    }
    else {
        my $flags = B::svref_2object(\$value)->FLAGS;
        my $number = $flags & (B::SVf_IOK | B::SVf_NOK);
        return text($value) unless $number;
        return unsupported('scalar', q(it was used as text and as a number. Return 0 + $x, "$x" or, for a condition, \1 or \0))
            if $flags & B::SVf_POK;
    }
    return "$value" if "$value" =~ /^-?[0-9]+\z/;
    return unsupported('number', $value) if $value != $value || abs($value) == 9**9**9;
    # The shortest decimal that reads back as the same number, without an exponent.
    my ($digits) = grep { $_ == $value } map { sprintf "%.${_}g", $value } 15 .. 17;
    return Math::BigFloat->new($digits)->bstr;
}

sub json {
    my ($value, $depth) = @_;
    return unsupported('value', 'nested too deeply or circular') if $depth > 90;
    my $kind = ref $value or return scalar_value($value);
    return $$value ? 'true' : 'false' if $kind eq 'JSON::PP::Boolean';
    if (blessed $value && ($value->isa('Math::BigInt') || $value->isa('Math::BigFloat'))) {
        return $value->is_nan || $value->is_inf ? unsupported($kind, "$value") : $value->bstr;
    }
    return '[' . join(',', map { json($_, $depth + 1) } @$value) . ']' if $kind eq 'ARRAY';
    if ($kind eq 'HASH') {
        my @names = sort keys %$value;
        return unsupported('HASH', "its only key is $names[0]")
            if @names == 1 && $names[0] =~ /^\$(?:decimal|text|unsupported)\z/;
        return '{' . join(',', map { text($_) . ':' . json($value->{$_}, $depth + 1) } @names) . '}';
    }
    return $$value ? 'true' : 'false' if $kind eq 'SCALAR' && defined $$value && $$value =~ /^[01]\z/;
    return unsupported($kind, 'a value that JSON cannot hold');
}

sub observed {
    my ($call, @values) = @_;
    my $value;
    if (!eval { $value = $call->(@values); 1 }) {
        my $error = $@;
        # Perl gives a plain message no type, so its name is die.
        return '{"$raised":' . text(blessed $error || 'die') . ',"message":' . text($error) . '}';
    }
    return '{"$return":' . json($value, 0) . '}';
}

my ($file, $name) = @ARGV;
# The protocol is here, away from what the application prints and from the programs it starts.
open my $source, '<&=', 4 or die "cannot read the protocol: $!\n";
open my $sink, '>&=', 3 or die "cannot write the protocol: $!\n";
fcntl $_, Fcntl::F_SETFD, Fcntl::FD_CLOEXEC or die "cannot keep the protocol private: $!\n" for $source, $sink;

require(Cwd::abs_path($file) // die "no file $file\n");
my $call = do { no strict 'refs'; defined &{"main::$name"} ? \&{"main::$name"} : die "$file has no function $name\n" };

while (my $line = <$source>) {
    my @replies = map { observed($call, @$_) } @{ $JSON->decode($line) };
    my $told = '[' . join(',', @replies) . "]\n";
    (syswrite($sink, $told) // -1) == length $told or die "incomplete reply\n";
}
