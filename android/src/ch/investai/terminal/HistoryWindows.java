package ch.investai.terminal;

/** Public 5-minute returns in integer basis points. No portfolio, model or trading state. */
final class HistoryWindows {
    // Match the last 6 bars with disjoint windows wholly in the past.
    // The following bar is reserved for entry latency, then 6 for the outcome.
    static int[] nearest(int[] r) {
        if (r.length<32 || r.length>141) throw new IllegalArgumentException();
        for (int v:r) if (v < -10000 || v > 10000) throw new IllegalArgumentException();
        int tail=r.length-6, n=0;
        int[] selected=new int[5];
        for (;n<5;n++) {
            int best=-1;
            long score=Long.MAX_VALUE;
            for (int i=0;i+13<=tail;i++) {
                boolean disjoint=true;
                for(int j=0;j<n;j++) if(Math.abs(selected[j]-i)<13) disjoint=false;
                if(!disjoint) continue;
                long total=0;
                for(int offset=0;offset<6;offset++){
                    long delta=r[i+offset]-r[tail+offset];
                    total+=delta*delta;
                }
                if(total<score){score=total;best=i;}
            }
            if(best<0)break;
            selected[n]=best;
        }
        return java.util.Arrays.copyOf(selected,n);
    }
}
