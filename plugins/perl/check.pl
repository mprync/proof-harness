# What `plugin check` calls.
use strict;
use warnings;

sub same { return $_[0] }

sub fail { die { reason => 'as asked' } if ref $_[0]; die "as asked\n" }

sub noisy {
    print "[{\"\$return\":0}]\n";
    system 'echo', '[{"$return":0}]';
    return $_[0];
}

1;
