"""内置零依赖 OpenCC 繁→简转换器（懒加载 + C 级零分配快路径）。

数据源自 OpenCC 标准词表（TSCharacters + TSPhrases，Apache-2.0），
经 zlib 压缩内嵌（~23 KB），首次遇到非 ASCII 文本时才解压初始化，
避免导入 opencc-purepy 加载全部 24 份词表带来的 ~30 MB 常驻内存与 ~40 ms 启动开销；
纯简体文本经 `frozenset.isdisjoint` 单遍 C 级扫描直接原样返回，零拷贝、零字典查表。
"""

from __future__ import annotations

import base64
import threading
import zlib

# 高频简体字集合：为短语表挑选最稀有触发字，避免常见字把纯简体标题拖入短语扫描分支。
_COMMON_SIMP = frozenset(
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说"
    "产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小物现实加量都两体制机当使"
    "点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形相全表间样与关各重新线内数正心反你明"
    "看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料"
    "象员革位入常文总次品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指"
    "几九区强放决西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压志世金增争济阶"
    "油思术极交受联什认六共权收证改清己美再采转更单风切打白教速花带安场身车例真务具万每目至达走积示议"
    "声报斗完类八离华名确才科张信马节话米整空元况今集温传土许步群广石记需段研界拉林律叫且究观越织装影"
    "算低持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般史感劳便团往酸历市克何"
    "除消构府称太准精值号率族维划选标写存候毛亲快效斯院查江型眼王按格养易置派层片始却专状育厂京识适属"
    "圆包火住调满县局照参红细引听该铁价严"
)

_DATA_B85 = (
    "c-kCX=aQo^41V==NC>2m-g^NOQb+@mJj|lve>}n|H?xDAB<qu8S-#o5zs50j$NFEx|7*1V8rQ#u_Sd-o)n9*2JDrtte|8~tX"
    "45}=2m0r)Wu(s3`s*BJ?)KNcq_f-Sulr4%`S7n-PG_g{U(ZgRMfI=ON?ou1*BkuxtiRz{_SpQ53V#FtZ&dpmF8@Y#ncDu1y6"
    "Jpk{EZgUoc~6TbUvQ_O(v<ctNcyF)Y)r)v)bRZ^fz0k?(Oln=%$X-_*;zAg`xkgkAJJ)-^NN8L;r6xOc!1IZzIg^<8K$G&N2"
    "VD7ln_;-+uJBbN}|&zis_*e?xop=UA!Z8-M;PUH0mKr+&KZ_Wy3(ba^fP-9D-FF#qnQ)SV3f9%i~KE&d+gbfrK3o?5!H!oSy"
    "B)|P)^EnUrwzi^Z~Ve}W>Qzth5zMa&0AOF7HbQM+pzT0&5_LEFGU1t|b=9R9CL6UXSwYEsIQIc6FIV)XT<0OAnUn?n!T{63*"
    "c$LOWO6Ane=8|$lnoCmdr)w{hl)co==}GyLu8*Une3!LHQaPmSu$WXHN%fvo!qhDc5+g6oC^5tpg-K%clWLe4gQOZI#zv<0i"
    "SbIR-^7TL>L)Q`nK~xMH{IxVQq`sDBvnJ2UQ+EyGfJvsX{JeaD$OLRuBDkJ)sr;+#9XCrv6z^f#GEDOJKacQ^=0mmSm(s@5_"
    "_3?BR^>i-L##wuj%F#B%Pv+8cA20ijznnZOfCSFZvpnq(4vk)uew;x1&Qc*r#sQPlkom6~RNXj_D?&OfuRgqmIZ}B;!NsTH9"
    "nCrQ26K8OO=QOeVSv8p*_vB`2BK(j1bhSj7sHsd(4ACR4GuC^(Z*EuYNJ>8?0T<}x{5C3D$yx=!XdX*S7Xm+l&`Wc33OCTr1"
    "TmPyuHvdJauhWgf$bvyMAezNYSZp%p4`*e5iBx_$rrDT0h)}Lh4OLxygvKc0ud$O4(n@6(wt>2Q(HQhbF$#x+G)5NKyZl{<y"
    "wRB&L6Q`T*>zTyq$>^InfvmZS^O43&+>A8m#LY=_O5CY5m&6UyeW#na5*eK^aii4jYKbchGd=Od2;EBJiLm}L@y62li8qmEn"
    "|NDUn<j@$x}RyuAuo-d93=L-=j0$x>7J6qH{EX!$?=E2k{pG7drFSNzRM=ZnT)>4(Up;w98am+J0{1gjB3g8BWq6LXA-}d$f"
    "4Ws_2l$Xmwa*-1cQ2V&Pr2D&i!=%(UY@iGMFW2PezsGe3HgU&X44>OwLc)x{;jU$z_~evg$fWE)qV2QF7@BSuVNs)OD3yPN`"
    "GQCD&2v4!z{Mkmi(J#dpJFauw;rFuA(Y#7R(AuVWHOjEss&;H8eGC&5`p%_In9WF&zc_E9UjT~nt~Om5<UQ9rr2rP(F-i!|3"
    "noc3HK&kelp$?F5JOA_Xi*EtFMN!UxmNfHi{x0b|i^48&*Pu?w%IDX%L^q&%r*U6`oM2+Ml!)5Y$z&VqAv&navd~<Y-lCLCV"
    "?Uj66Ni0*d<TFdY>m;5hUyrs~$Yhdu4VhB%-9tuCzAj|SNn}IDNS+R48cF0qrUS1hWZWd)K<4t-&>>q+;wfYsfAu$HgXFV?>"
    "@E3hAp1^Y2XfWF`U7$e9G@W9N#ZT!dPzKiTpv~%<Q8zeL++5gmyq)z>p||C#52eRNj!wy4Kg9*9!b1{+y^or$mbv%LB5zoMa"
    "Y+v_Zsqob_e-(5|to7`R$k&_bi@}7h}ls4zj{_RznT)uOxavA(KQ76vQeODCCll2ZcfsexaZzpFI@H$@c&S3vw$c)FHQpLM!"
    "=hpwLb}!qtP*8w!F}=$GlNbb*4C#62h+(wR|$!Ub|WC_Iv{&_4efB2V;}Zv?qD6yoH&gQ5o79g0;bHlWyq!WW8ND0ZN@g;Ei"
    "U`{cQTQUyv?C^a}=fRY2R9B4Xd8PH59MWFRlXEFwD1lka^GiW~OYtUWL9nfb`E`WZ3vIcq|$_5k-C|jVvpxg!BgYppc0hGs3"
    "UPJi^<vNrDC}*I21APePhq5nF{-m>E5h{7mn@}m>=l~TB%3G+ELGMAO0{R;&RnWgsF`?XmO6|{HL!|-b98?B>tuh!{s9eBkq"
    "_g=9j5btuVDzCf2V)3^0mhi~BQPdVxq`8P$`_2K)C6NN_FxRaI74Lt#`Qnx4Jv0ao=}n12&x&V9-z8`s*h(4s%NMk!Ia4mOg"
    "RlTFkhHmff<1rfcXaV3RWL16Ra6nZLn5gmB2cHRR!w;RvD}StR>X)P|HEB0JSXC<OmL--h}1~>Q|@-P`^W?4viet+t7@m(Fc"
    "1DjUL#3I`gN{DnO$PEh$-MS7<%qdxLgOb&t@tq3%O_0(Jx1)BpViwC2!};%5S#0kl@oagyg2Ixf`nAgTD(f{p-cL+1ka6uKp"
    "7456z*+k<WeT4U&1Q13!_0F4oJ_t08E_ms}$6m{=lx1jryGO7l>64YMMGokZ_o(*judM#+Qq1S=-7J6McjiEP!))0Dou)EN6"
    "ge?!fBeZ7F6Fr~MJ3&pDC0)%Y(7S<cL+=TVCiJADnrEQ*hIRn`EN1V}FNz^%&=-;(^ap>P3iQX&97A8~sJQ|C8Q4weufdk74"
    "cKky`_R2YUqJSuA3)~;{U_9S(0{?(hCv3JLl|gKmwpxO5e(`-l?TEo{XVphFc^xxpD<WM^9_RyG&(TYO7ZxB!48^z7#yMAfP"
    "v&tA-Y261A`!Wu3>P8-U<e9DKOhG%s~49!z^@N80KKGgke6NohKmiU&_KzhlUNqGPF-Htg=yqVFP++7&e7_215siXBcTPyur"
    "wT;TuLK3<DT7VR(R%4Wkl_Ixzges0YIZjKms?BTOO~k6}88$pNOj)IBU<DmTWm1k;n!G?+e64%@5<;{nVnFxkVb1Csz|10ia"
    "{On7C%hm#PUv9gAlY#GA50^=^s4X(C8LSS-%c@w5Rn0N7>gZThT3z#opJc0QNrhS;-;3TVZ6CS28f5EH)b1A}?5iDd=7ZxKJ"
    "&tNf2-D4g^?O7WZCm0W5aS<3#SX^N|g~c5vJ}iW(4~q{>Hn7xwL`yxLHw&;dU~-0~_1kc1gJr-{igjZJ%N|Ucu<XO=1<L_UO"
    "0XRL=bON|2Foc-gn0&&A}mGc5iBJ^tOl^$|7^E(U@i<kERV1ZVR?sT49h1h-{5~?HG|a@RtsEgU?umPTs0q9y<lC3bq>~BSg"
    "&EdhjkX#4y;00d$8`n`Uq<S)-h~fuo=Uq1X~lfUD$45{e+!Vp{F72<mU|gEbI!fpUdOJh5ZIL8tf0SD}tlT)DE02>@MK=uyM"
    "gT{Yj8HF*pu5Z`kPI8oVfi+l7q-?hQ73a6{My;70$yU)W#4%lvq~JU9pNG!g27r^BuUo&ozCcvaYG;Pt^hgEt4a37(i|eFAR"
    "<-UB=-%*T81M1Bjr6YK-<p0K}zC-0f{7Y=#Y_23}o*Z2qrDO$$|IB2ru!om0(uHYc@bvRh*d^UxH%=Y2%gu@07Q92g`9^`Ga"
    "&A>rKIdD9}(FH&A3tfLE3q9}`;E%!Iz;Ocp7LHl)_i&tp??R~$z6VEf)D4a^@b7RO!%2fv2~K+QwBclcAHm54{{<%t{21g&p"
    "8`0S;9P;T38yEVZ8+!QJc4r>&I>rt;k<%#4$eC`Z{WO_mtPmo9>_ty%%P;i)rac|t^r(naJ|E22-i1U=Mb0><RNIFB+Q@-mo"
    "5Z-sh}WOz;z9Q2bVY8>TnsrO;)pTi_`f%fSc5EcMas(I$gtErpItEKyUz=yma6$u^;B)-h$fz?jkb>_nu4@;68)v3hp9(3HL"
    "2rWo8FgAw5DM{U_XdaDRzIZg3CbA_8MLf8qXy%M~6KdCFSwFyQiqM-#3ac(mYAghvN1dw9sJcK3isPpEqEIKjh*#|z95B<nq"
    "k@O0rRW#bi|b$H(4S7v5F?w(g3o;7&ce{&07U3kXu>cKOD*H{ES;5CKk2wqEgX5l54-9O<al8*55;CY7EOX^gRYE_#-=t5{i"
    "l>ObbQ4XvHL<O++5b0oTAhIBgA!@VfLNowt2hkX;BSe$beLNtVLfD5$uIU^^a|jy{Eg+miw1n3eqOCmHClHA+2c!-S>k!G+U"
    "WB*_aRcHO)GH8QK?=b522w)C4~Ro}=Y=hXw}kq05AV{iOp@9;mRqI@QtZAhh<%Vc`rU?i|5s7GXYihaRF>}zyj?Yv`3t;v@c"
    "t(6A$+P(x8T!&PXRuYL?C@;@M(jTjw=&BH~3`XBf=y2NGf%!m@Q$piP<%0BFq&rx53;5b4SeGFeAge>OL^{2Cabkx!k0fKVv"
    "q=`~|ab%tx4wurMV3jD->AJuK`n=VBqiObH7Q%!XKq(nY_9g%5l`SS;YIi$w!7SuC1Zm|?Mp`5hJqm_J}~irFU?mzejlxcUh"
    "yI+!V7(Zx&-i%0G^uz1CsP~IUdVKMw$J6McSA7Jr=-UUlJ_-?UO!Muy5I%Y;#YJhgYQWFasEOoFbec9`XrG==~#L@~2D=fK~"
    "^RaZqOdh3VJ~~*s!?%Q`r<f?j(o1OTsAZ(FQPVJcMXd~B3$-d{zNnd~N#9Brvn*;8ZuU`|VkSmyiCP1-)!*uk+77cX)GnCcq"
    "jpEFiP{4*8PuMb^H2-nTSH9@yG2dx)IdFhSp#(q^%CkW)TO^gy^H!Dbr1Cu>OB;*>ptoi)N82UQI~6Zf~JXvft4W|12kf+?$"
    "I1$^^DaERzFysqPb(;MAOBxgQm>y(7b^8Kr4@B7p($T=4h4vwl%c6SRJ9&$LbO-x!Vsnw1!yCp*5FWinR<HORNpB>|t$)<^p"
    "R+tgf-<W4(ZN*<*_J4mLEbchOv8eT!x3->~+<`W-6^Y#8an^{`PF*)nRN6<|YljIklCIc)e?9bn^%l^HgKV~ULsD?MyPXoc9"
    "+(VSpYlFs3S%^FrW*sNo-flV8$Gi;9kw$h(sb%9L*@WkdCjU6`Sq#iribg?qP<^{__bj8{in-Nw;o)~G2%`cjBw6kce(Jr8M"
    "MO#B-k9GyL2yFwavTFZrr)am(D55<;^N99TblIXk!|Dp{IaWNhmp|yXn=U*PZ4V9M@UfwzeL_P>&sfi*eL?Gic7SEs;ek!*h"
    "uA2gEn7{{j<NYf`~9~)q5Z+~30nnh6tPvp<_&-USb4l-tA@q`TcXScTY|2Dtv=Q>*cxIp#MTJw@*QJC=7p?@ttD26*jizuf-"
    "MK@B2K*c#<qp+KDKRa53t?kV2$k_)MVy{?JBmP*gjz=hwUMD^62-mQ%o1{4|Yn}-eaeY9UD6ycBKEn&H+2mbeYd$Cr&~OyE*"
    "K3vAe|X0(%;m8un%8j{P$B4eSq7FXLc;jJ+5KI`-Q*kcAEo>awuMK@Yo694x3^#DR;091aWEZ{bkhOC=m?*z4m^7;GF$NSy9"
    "CtVw~5LlLmW;S42_4cF;X^1^V3y*Ca$lngL@Ca(>S@<}|v(K_A8+Gxvi3`a*C`8Yl&&k;@nH0n6L;jD<$@P9wT=^E$fbXjlX"
    "{EOofE?PLt;G&Z{=Lar&IN9Q2lzO>6F2*>X<6?@F11>JO%;K^DaUPcyTpGCS;ADr(E>4!XoZ?Jo=6?qZms_0axV+%3gUdTEK"
    "Deske1@yb-=T(UEnPONxUS%Mhie-rF0OYtU*P(XJO{YG;UtTj9!>YSk&E<#8wbbIKeB}5MutV)d~v?Qt$~vQZcUsxxV3RS!|"
    "e(eU)*kSCH)<)vbc5AWo?1mBd(6Pz2ba_+dE1DyNz)*#$6WYd)(!cR~>gnoJ?@nz(p2!Hm+mb^>L=*Zi15q?q=z-TfyDp@36"
    "w%5@!$Gt<q(yin}dtM3Vb=2yiDmIJkS_Ncu0FHE<W=e1p3$u3X&fIG^L*!1)^YQyhi3U*PJ1dlz>O?)`LWf6>XJvqz_l(>FR"
    "ToG;NC;e3nE6t@F(7P!oyv&5Z`&LLg)0(6eJh*3)7+6kR2%E5MSsdE{k^Tg>4od~x>bn`eJp<9#%3tcny@)dM#+`rHr;6_Jx"
    "h_f=fV_Z$qo!~x3R~#y&QgvRA=!(K;bho&jp}WIb6<r4>Yjg#ad_CM~=$^UPLHCL?5&guCh>LJ{Mo+HJ8hXXwj1=6?)kIHxp"
    "GVJ>7+j%O!<Bp`lU`crHBu+&qu0cl+>5r@+(55`n*w^hbU7HHH^F5Ny|-#^@L<VP91nH$ws@GLx5C35y#*dFQc&XI@jG2oT)"
    "&%m_~J2(#~vOHJWlY~#N#4e?qWQy@TlQ&_jf+x(Z%Bcj|a%#@F+tYk3Jsfcs%``_jtVELFhvqXYd%o@`}g!_w_UAXVEX=F+g"
    "9A@2!FU7yTQaa#Y^nsgN!Y7d+|c&+$~nlZK}yo?3Wv@wC8`ho?QB#FOVSp00Qj(hpvTc((q3rEr?#IfT*`FHOA6QEK4Q1+Q5"
    "s-S9fb(8pkp*8&E2JiqWJKY6@;Q%~#TUBl}K@A5_+pcK1W8Ktt7a_BL@tAmd<KCAfHftJC?9;6_6IC$CM<A%=)KJIv*;3LFa"
    "5uYMziO(TuHGD4cvcu;F?{j>5cr)<%L4o{|+eN-cy1aDpHNl&XuPxrI`10|*!cfP{9>Wf3B@D-SnPNCkoqGX87oW0l#9JA|E"
    "8Z6v#`yYTRKUv?qatMw7*+AU!pLHCjnS`?#K^;ogOQKX1fvT+yBIyd6q+aAnixfRt7G)RXn>K3nq!>BXA9#Bh8o5a{Mrj8X<"
    "k+sFYsK(c!~EZ#vVRRj4ycKVSGa=)8Z#S>llCWR>F5yElhkj@EYU0g+UhIZ2{Xusci+?d+-++_#WbWgzshQPP+JB;eCT|A8#"
    "#upD@hh`+<?nfAK!UPX_OM{1nsWuPNb8!;gmdF@EZJDd0!Ew#Cm3pAG!1@cPEj1|tVQ;_N$qT*1)Bk0%=q@FUhU@pHyU20x#"
    "_>kPkHyjAckkznJu@OPc#x0EiQOZ>Kf#{Ks2I>GM%!z_M>zpC#$!dn}^Q@mOD6}^Y}-Tqx$_;oQ_<M)Jb6TfGScK8i3EaErD"
    "Ylu=8M=ShFIet5n6uO@wW%B9r{U9m8qXkJR{j?~f{awD4DdRPwjDZ)OGBv!_C?gv-DI>Z(DI+nlrpy%I8f9kqE>T8I7f@!4S"
    "CJ;$HYjtFX9Z<0_%<l>!Ow`YdAuwsTfk^WSyOB=rfdU)CS{wc^LSIXjj>JH9!7i0_S0n;Q&vc7l%4-w+mv16>qA)yn+;_p*r"
    "t@-|Njc-hjL-^3@KkrURBBml+ROPj@=m*C51irR4h|2rec$FBP#YOKc(V=t8FT-sUY7y<u_FHD3_t)`S1RwQcl>~R4P(2pi("
    "(q>31qs)0I}BQj^UsmF#p?np3GuxiOUnvht$RJY5+zDxFfV98>8``2&?MYGF}H6nv8u_FiR0T9)!V(sauDq={Y~(wdatlGc%"
    "BoitI;C2d3nS(tKtO_~7ylIBU~BJDu=A!&kePul(OekU!WQjN5j@*Zg)D)dOti*e_q7euQ(=~}wEPf0f^pC!FcxiaY;SvinC"
    "q<oI_b?UsXq;G|3M*1NMh2ZkDrY=7Z(m!x&Q8@!)g~}yZ^r_sVvPtCtD>o{?seGeKhs_ODhLS?5GD)5AK$QhmDpc80IV2-Pl"
    "{*<PG7e<C$<V1<6{0s)`(&J`dZ)^Zsu39%GP6{9l9`7_iOd2SXEKXq9Lbbi9X`mkVBH~eM}|k{K3z@nWIAN{WV%$9{*jC^nI"
    "|$PWS;**lgtZS!giyoMdpJl(tkqnO=d{ufy{`iB0DAt1uH|<Iayf|x}sVv)>u>RL)MAvXL<cnJ)~Nl>R+l|s9}(Gq(+mh0X3"
    "FXuTx`1jXO2=Y`v)AkTs;ng{(6*qST3m;Vn&_nq{ijNL~`|WKYd@>X|EQcBPq9b1W1gHRn{fsJSGoLCp;{9@KQHcA}>LC+W3"
    "$BFm@djjTR3pVW9#^QY*Jns2g%`6Gi3HNVu<==Ylj(T?n*h#!(&p?XYqjcN_DThz43Zl|kFhU@{^O|pmSYX7EIm296{ZL*Kl"
    "S|s6?TFc+JJx;<swHN5OsqIoLqP86G9JO!%`*(QT)Q(f<ty4#%c0ip9)MnJ}Q@2drnJPZ1dz58|x*zHU)XPz~Lp_5!KJ`rM%"
    "&BKn*P-5odR^+xsdJ>>mO4}FNvA};voJrXccIRKdLi|C)Qf)KevUd_>X)dyqrOI6m-=Pu6{%lOSN94@-CfYB-=ofq`XbDs{+"
    "zl2^%vA_Qh!CA4)xd6)u=DKdDP!ie?oofEU7O$eW@?|f2e<=uE;r4Pd2zvU%oMjB?nm=<Y+LUf%K>8>XV_ti8^N*JZW&DK}d"
    "r$4f8nmX*i-`mxdD>)@V3~)0>7%8a8OSqG6AQTQC<i+@;Q^MMH-rAVv}ppCyeZG@8<AO`{EsK1tlAu_+4+8rNWWqVb5vSsG7"
    "hT&GEoMkY;0Nw!0i2~C<bS*7dJmL_+alxPyuxIt4*ZV;N5MaGk+QonsRG_`5u(R4r(l~bRlF3s~eI@5ea^DNC*H1E)SN3$-?"
    "eVPqu(S~VEi+;MUN3__}yiJP(%`&uj(riSFkmg5P#5Bv&;+^Dfv~1A4Ps;(#I<%b8TxOQE7}0V|iy<v#%R4RKH1E>#ljMuED"
    "$smDD~skCTFI-dsne<{yG?1;r-ex?(fLa&hh`zIT$+7oCHl)(g6!+k>P)kU)@|DMX#J&4fi@<spR}=P?bD`BYl}8>TIWfgET"
    "1`T9NH9VbEH*Fn-i@Uv^mrIL7Oja^R(6J9Mi5yJBxNYZA-MPC32zcMz}oFZc1{Bc1PNpv^&%GMEeY%9<<kz;*|DP+AV2s($="
    "TFr4}99&uIIh{ham<+AnDPrv09FSK7P3M72NAenQTkoH02L1~EBD+CRwg$!U;tBgZ1=PR@axkeoHS1#(8@7RfQm)yUb9EBDH"
    "s+zL5)atG;pKPA^8w?pnZb+a;%#R(ls<hAHvl4sCiOJ17}L84vgs3lK_js|%l9cy$LlhoLw1Nj-Q<j60uBw4>qhX(lu9k=9*"
    "keK{ly7p$|&*<<af024^p<R(Dw0k-X$-mNJK>jmbA3t=;&~ZbjT<YdZbTY}e>C|AmL8l2F9XieFn4!}`mh*I4k}nG`9bG!T="
    "rAHVHwTgNfoG4-BL7I|V!C#hbT&kX37xBSc+t6)lvi}_)6u50?C;ZgM8_SSr*zKJc}8AL=haWrc~72vW#0~+J@U_VKGJbd=L"
    "^)cbh*)GMb|Q2-gF()HA~kCT^zb@>2jp&35E;0Ug#oA0i6T7-sv);>x;rEU4Oqd)Tir*!Wjh_3LOe^6fP;qr=Fy{pg`e<f+B"
    "?r3Q82tDbOffQ=n70qo7QoOMyY*ivp9vD+P6u8#Aye{7}%M(5IkH;faC{Nu?BYDLhlqqwq*UpTZ{v1Cq=g3`wrdU_^2y2V)8"
    "Y3MR6BkAkVFH>6-rVMu|ORE6q@Ws8CnMI{Q(6y+$mP?V+MN^<uEHwq&PUKE)WgcM~+qBAlm_>$agw+uy9x@AS^lx{hSbh_ms"
    "-q5W;QGss7r23*;iJ}VKr1qQU>1I*XrCXgMn{I82#&qio_l#~sk`nJWrl>`?2}KjS%_$nuZ9&n1ZfhZ0&}~CepKemL6y|i>Q"
    "PiZHBfw-J`gcf5T&WFjQpbo~(SJy{`~N*ef8qZ5W=Ho-y3wn2&r;N&d!C{>-3ubbrMqZ4qq~$&x<PlH<RZP7DO%Fq5akPWuT"
    "r$4yCuYXy4NUL)4iTlW4brcEYaPjs7CjW?6Rf%h$2}S3+;jK6N*i`|BNrY%qaTOeJ&!4bQgF}x-Th;=)M(VpYA_I9^G9Eh0L"
    "SqPWJ;v0o{FyUUV0vAG)6@ywLqZZ^0l)A9N2W&d~h^Z_({Zp>PT6knZBOBi$p4-Xt|{bfWu*B2hy;c%z3n>Ov2V;w(KX6m02"
    "XP~_9Y6eHB=(fH~5Xj0_RL*RMzXi;>gN0;I}J$e)u=+P%B3Lb->x{oo%WqJr)iyi`ZTB65{;ubyTB$wD@NpX)JE3tz}+E84j"
    "$ByC-J@zE8fQLtMkse1`KG4IbP>6oN8P}%Anc@aLE)?tZ2q==h?-YxE4_THCpVG+si(-u)5lf}~h$*hnQ|J1Io@I*r^sG?4p"
    "r=7`lb#Zdg%dq3;cL-T!m&)x2E|K~`v1o#_$KrmQam7urFcY7!8E1kl;R;hmtcMAx&1}#)1`P!Pfr91>4D-oJ&zRc>FKAQ6e"
    "`b?>~y84`0GYb0kEa#HK{)78Bn;Q=Z)mJJnwXS(DOlYo1RZ$xX@Futmzqw+&Vqqn2G2qe%sSaa%dr-SN`YpSCL|uUL}ehdg-"
    "!or&mo_#`LPEC+|tGCdEFzY?&L<OMIu%OAsFEHK6!FFF9##di{PG(W2M<7wfMD#Rk20B5XykJw;b~ITZEi<&wM(U-F(UoauG"
    "o>Xu%D^h7V8Vj((Fd?9&L#G>3?h(x=GG$QetNP+*7Xp}u7*=kNNNg~4jrdam)P%Hw!i7Dywmr5jfOJchUg_>F{Dby+UNZuh*"
    "jD~Uo4<r?SAkk5yct)X3@s7e4%Ht%I+PW{vv-7iT*cDNdlO;wahYe(~rf@{D*y^pMn11IIdq-~_#zT5n>7Apu^}m0j_ki9v<"
    ";cu~-V6E^>D{GIiR7{S(dm<=kHPY0lRE9QqR*N>Q~K;kN{Y`ud6nsNOWmR{+_@Cdx0$?VB;|><r>{rf0exTe?a}v5-#%wN&T"
    "Khz<jjJz9T+V+J5k+;vp#2AoIP>Y;p_#L(z$Zx$=Mrc_nf_RHpkfqXRDljan|H)l)9xFXWvlwIQ!wO!MP&m@?0o#KFbB23uP"
    "`0Iqz~|2`!Ba>vU<JxUf&YM=r?hnF}w@XSir_?!(0n=XYG3bK%a#4Hp_*bcDg@qRY827q46xaPi5x8JF^0d~>PI#U7UioLg~"
    "elGMgrnsHt%ut+!Km`i&uMqGNO&UwwHH|I-S`f$PI(w7T1YogqfHIoZ<)@od8u+~kNmNY#sR#+Qw-eGwb7iz4{xX@y4!P<zm"
    "HJDr0cF8kfEri;Mb*W@5)^#Wbte2DLhxH0}x2$)R9kSk2n-Z7%te?5OOkHir<rV8oE^k;raoJ@(;<Bts|H0)eS0d0&Hnwb7T"
    ")jZ?#b$-g5?d7r3v6|`YO%FobHJ9+7+h<or_+vWKA0BQ0tjzhds1HB^BNmfu2<MPbKOgx8rK6h$6UX$6>y^rwL3SOY#z8FrG"
    "ADR<J8qHZmifma%01W#tomv{*4ElD{e~q(hl6LV|~O;o2{6eEw--QY;!Zi%?VpYZXSdv;AYH*$##ZKhwTzP4{RGW?6AE}H>V"
    "ogN473(`)p*{4t|pCH=84F$(1<rxYdH+pa-=aw<g@Ia%;&=gIjBEoVm5(YJ*z`HeGJ{qVkkm-~Xz$vuy6TUE-$3ZHvtbw*{W"
    "ZZJR4kZnxQzZ;#C(w|`J?++J|A%<a8Ag1GH)WyI|R*SFlh%Camx*j{q`EyCa2$#DC`ol@$Sv)s|yoN}kawtTBx>2jw5+YxtK"
    "+<I_F_ULnG%GRAb8#e3Q*>iozooiyZxfA@H+qosS&7Bt;E$)PD&bTWE8*^9m-g9@%<&eAUpY^*AcaGdWBzA|p0k;G0-r3N(D"
    "~YaL;O>iCF?U05h1|<<eZai}w=di)ab?3jiGdpTDnGWK!N!Yw1Mb?~n{Z3|l7pi*_ZD0gq5~99+zZ*Baqr9ZG51T{%5lG(de"
    "bcT+psEdf5`m-_eb2XaeoT62luy0D1D#%9uGqvo_QGYsLi7i4?G@cg!#?mHV-m9o>En&Hr)U4c*p%SkDom1@}$7SD^Dgo$nj"
    "*s^%YN!Nw>q3h~*ehzC6kBRBj*%$f=N?c&hVQ=c&b$9Z!3*Q03_;b;ZfkCHId!m0ij_^?7*V>4p0)PsO8^h^KcR)_5B6Aj`8"
    "%x~+A2mgPa7XGI=sJS%bk%QKV57SHND40zVy@rP$E9*lX`7lsbcraYSSY{^3*+KAXA&qR$H&jfmfXLla7c^2_d=0EASQR8_@"
    "9@9LpaI3*{8%I9R+fc9aTvE)O=R=T4o{yn);l+gKM_xQ&_2OlP7e!vylvd^Ci05lwj(I6F^Zzq%(C@s`U}f@3hB~i$yeRSN!"
    "pjw}uDo3E>dC7iucAa!!a9?>)eNsSUaomv{{OA<!soRu_IvTV!;1p{eg)om@cL)dh}W{;lGig{mUt~f1717481dS}hRg^IkJ"
    "qPkJ09~|bU*M~DB8T1tEj5+M#tHcHwJIBys>zj=S_{b1>V@aE%K(r+Y)bjycNo!FgU!K^VZ<anztrzHoUcX<0RpQHy&>*yzz"
    "Nk<IRP)b>2L9+u+Sh*bcl2d0Xa9EQ1|y-n`X$^W|-ow;A5%cpLC`!rMD<MZlA{8{TF4IOAQ8j|<-A`MBhr&c`|LDtz>LSLNf"
    "DcNQOaysM?&vd_CZABC-vx^k>{O+KD^XY=vEyEY#k-gWrs@~(^J9`Aa5Jn?SG#~1G;Bqi7E#(cc<ZX$yL@1}f=dACU9*4-^x"
    "9=p3WA0NDv(q}s1-JXvT?;JjUd3WIBhj(W_K6w|gU*_GN{XFkN_A9)L@G1(%>}Po|kt}-bv+U=1Ut-_jeMRI=c`q<-ysxvb^"
    "Zuv*ocB%ko4gmVOOD;Q*st-v&GO#fci6A<zRSMG`yTri?}zLcc`wh2<%IVW_D$Z;peYP<_V>JBu)pBFpjh&L!+x9hd-l7$m$"
    "$_7%6pgnE$=<{MUMmfvh|Vu8ShW*_jrG1f6V&}`)l4`+28Q~#=dAIS<MuA0<6#bFZ&&K<mj7gb_(pb*eS9<WJf^S>`3%K*^z"
    "gWTr*A;zFl@qKCakluzzJoklxu5a1(X}(3zb9`$u*J$$_02`vZ0aiOY^)@Yq?g@3XUJ|HO{qxv{fj|H6*Le!z|^+w9o!{tr%"
    "k%CaNcf7to`O^Zkk#Nu;y?tIeN`JoVrFZSQ;$P-XX1}ElIg&lFJZ2RR?p4}Xu3hWm6RAN`-lg@6L{V%%)`ww<a_E+rI*nhDr"
    "fMRx=d@8bQi+ShlO4NnycKMWJcgUv<yCXiC?2h>~VRyo(F}u^$TUFSd^J&elxNFC*lpu1!xGO%j*p(Nqd1ZIQry;vrKGoTES"
    "uSYzz^695M`#L%+_C1FU3pVT@#acA3dcnRYwTY6)Mr<a%RS`^@+!LzKEBy~vj1c^<kNs%!QEl^!+ywKhEE22Sw1z{6ZAHF1$"
    "HXziC3%a$>nN3*(*!)V6Va_i#>}^Blc=Cbz!g0r!9LeJ~i0u@M+GT;9s%V=hKG0!4IY<XHO`_3JdmTd|I+M|Nq_bY093!bJ+"
    "9v<gq6pUG{$PUhJKv3D~>xQNHpVGH>j?SPCoe!>2tTvS4@lAfY&&@u8TW?iT-kjnj<yQ2rglgPb^X!3WXz!iO3k*Zlhn94VX"
    "*;;_}252Emq4-$waK8V6TA4K5;AH;2EKK$~-n-5dyJA9CAU~c#z%HH^Jz@K=Z{RSUSd=wc0p8`HSup+|6(!wB7R_4R!2k4k#"
    "KjLGNPh~z<pe7kf@`2=?YBG}aVyWSbj}l2;K1vdknKqw9tY~-V<A84yK8i*{BOxUI{bK0wS%*uG&lXA4o$JZ-#OKzpRy}(pi"
    "Tf-G-zxF>&gUavOfsH)v8n3vMXnR8%9nmJ?(=2L!I&=-4kmn=axmk|jDsm(<{T{evfyCOmn{dvw&P&Smpuo2zBn8>d~rGO`Q"
    "mY~<crUNY;)q^%9jh@GJLsmaN<kA!Hq9>4m`d*l9$XpIe73T<lxSih=UhjVh#enyg7*Y^5x*k*9-?CU$Y!s_?qKej<0#XW%*"
    "j*;LFz{-->+I_*USn&cTPT6%Jy)Hu$FVwaK>%Uu}>)eQoni<7=O9O}>g1%X}U2t<G1eG_5^fCw!~%b((Hp9lp-^*5d1&Z#G{"
    "A_lmDeFlBzl!I`fcz8QSo@~zERLBHdx%Qus+f_}r-1K+BAJtY&79q>)KZhY(VHRRiXuMyw+d=-=jzP|Z3<m-oTBM$PiahC%D"
    "CD;X2j{^ZEUeNg_UXT-KiHR#e?*|6o#8oEW#4$C#iGp>$l{k=SwnPV;Z+Q+{d~0yf;hV)l_dkQYcC8HuL%uCJ82yND9^V|ki"
    ")HS77t7rEzT>;W_Y2?8{Fw9i#m_oFZu~r{%!lPg^{nu#%8vrSTB%#B^Q+B|C%>jY($|b19eyqO)#TTTpANqy_0~%K3i<J1dF"
    "8t`gTov@?i`l+{^YR2&nkxoKOzoIe&ji{lIeoO20wicoBWt?X!FzKu+0)MVK3cfvK$Wh@#1it?uxQ9=U0QnHNU<bZa5sVoCm"
    "3RqYQ^WN9A-^?s8P&_l6^b-&>BV{N8b7LTSj6<gI#vqXxenj+*@5bJXIu%TZeviX3&*-LDz)`@oUZ3-V@*<i3^SB%1PD<gfV"
    "s;7Ia8z08rz?<Yr|3@RL5_<iO`E}FW|(Uac+M=yTgI12e4auo6V!colcJ4YXW#~jHcNs7)m&!0TU1=(2VxX7Oz#~OdK9P9ka"
    "a9rm1n`6QA;n+wWsX5{%e+nGiSe1nqe~KKp`5kfG5rH+1<&f9w91r<Z;&{X#i{mkW${bJlV{km>kIC^uh-6{Sp9;qt{%9QkK"
    "s7kt^G6hM_<iKq<Bw=~lm(k(pFgsE<&W%f7n=zC4{ej<Cx2u;;*V?_^G9Yr{ONN1Wxd4j%x~tMLn(&d1^#sSEht6f5`TL9)<"
    "lF%2~3aQlC$fwV)CcYZ;Rhwe%EEH%WuIs;P(%j@Q5o;{GQ1`$maYJ7cTfM)|Sh(E<1{oM9mFU1o44C@;&m$<&Pi`bQdU%_#4"
    "1*qB3px6jY|q-@eK$`71MLXzWzx!r!6FR`B^$S%bfIm9_Y*sjR5+QQ0<s$12-b*|o}!RHmY`!q`;V8GlDAJIByh*}cl-R90@"
    "W`a@+!+*D=n6tz|M!QZUPK2@fyvZ2a$RaQ*)R=F&Hb(Jgdx2JL%fA=a^;m=FuYAO?{TwP^0DnC{En#$i)?x+eSmA6%)oV@0$"
    "&{VmXDzsG2Q-zMoZ&hKMx{aPHY*kK(_NljjtHMF$8>(<pxkwc*D*sdkIj;?24^%Exg}chvRUuTlu_|h+m{Ubv<u~g0Z#z|0>"
    "Zsyal}5?4p-Pkg{V6wVs<fnQN0nTtMylkg;#rl>swiAikvMx*y2}m^rDas{tF$c7i%QF@;zwykReUSWP+CQ4b+CF$YpSNK+N"
    "xPnT1z!GrL|SFs<f_Z3QbQn%S!93rm#qAn_iSQR!v=Lg4A9sZK;~J(pIWjSK0>4OQmg<=%-0k+Z(0rRkNwIi!ff5c1?FDQ71"
    "?}Z?CkQYIc?OP)$>5FV$=-EmTcQX`f^rD(x#oXQgLU(^q;{HC?6WRkNq`f@&U=UR2Gs(xvdQ9i>Yw+gqjUsyR@4Sv6-$H`3i"
    "Xr*u;_$4a+UbFcKeYOa*tP|c;%1#?5`f_9>GL3>pC?~kwprAwqwZ%UV!n7vc_L^Vb3Ok`!1K3C1D(gkl{>1);Wl)h2Tq0$Af"
    "=x|haRq4Kv7L<NcwyyMx4Dw39s^(qkfwHA9Xl0Y9YQB{IQnsmd!F*EsTQ#3b|0p}7^sj1uRat<4R5>dmimF_M$4-??su`)Wu"
    "I!2`mz7;s<%$?dXboj+s%$FTQ00cQbE+)2hV7}cKzpdNIP$8>17(*~d8llWCztV576e|X%5t9VgDNjn^QOwHpQ*}gk^59-!F"
    "N&RZR#Des_dy|tjY(~e5>+N)?cc8RV`PQ@5-*JvZSP`Og)u-Qsq$DO;wK6PlvZGh^&w75~%W5iNh)xW#3gLD^nL$`PGt<s^p"
    "b@Rh6Q$N2;RBimxh?mPA@bfDKedu8^rP3BIMO*h<_}=_q@lDm^9YR|KA`Dgtk#DkGk^RAr{@hN>);{ZN&)vd^lrQT9|-cFMk"
    "~%3ewIRvcxwRmD}m-8^O2RpqSgiK+-P>EFfrnyNfhE2Ane)zVcZQY{f0t5#VVS!IuvkxNgK%Z$8gHI-3Rt*SCK)toCsuEevh"
    "jH<F%%BU&3tBkss(o#lKwG3rQsEHMfzOo}_j8&_mjHznb%J@0trVP=%r;L?qiS)H<<(08ft(G!&s--DI^cPamKUBuyr>!9o*"
    "inYBS|w$iR4b<p!SYtdUA0VQJXOnA#!DP`R7R|t3sud?;Gn8m)tabkPP8>twE*w7s+Lr%qpI4^y;WVc_NprSw^X&RT5DAm^@"
    "XObT2oc+sn$wW`>J(TRdK;lRfnoIR8_gd1y)r8O;o5(1ouEy1)is>Gu4t^=c+YQRS7y_TnW`nRpk|Ce^gaaZd6rJ3ddfxW~%"
    "C{)?8JOswGMbzP_qn{;MfoI;rZN=Q~xEz>8HiR&7gFCFJa<GBc_*R;Iw)DO23zC{u3xb6J_iUpg`6IJJ~1AOmFz$g47?{1da"
    "870SiRG*qjoOjETp%52I)L76SpdMH!kZLZ9LYIc+<U?XJ;qPH@|Q?jXe>Y_~1yQfS~wO-0R2>6vUkFvL=O!3S|nK#usDpNdj"
    "S7xYMU1i3<q-uVCImXJVc2-#h)%q$+Q|+R%<UmYiP*LrMvZ|_mQkE$?$%;Ix4tr&_RJ*OLj%o>GPqoYH_kUMNz*>W!gRG%yO"
    "J6Fvb4^+D#F7ZI=Bk}nmUv*NtR>57ur{hK%Ufm7lqK;cVjb0rmF1~+U0Da!7Ovy}?=R1p$~vibQ&|_)Hk5T$ZJD{LwymtY`n"
    "HtykaYi1)>E~s%KH91Q_HLNMAb^dT~##=yN0SsKKrQJ@31sgO`w%jO^n`GwVELFRIRSsGgWJ-_E^=r%KoaF#N18Q2C{rmwUK"
    "IfRc)-=Jyn~i_E6QPO0r5#(2Z1Wq1qi)Td8(V)g-*+jMX+09D7xhkdbW#z(Cb*O0JLEL$z0`_EK#})xu=`R<%gBc&gg_ck*k"
    "Jz~pS#B~A5J{TE0LRhNrL&Q|@GuFk41X*f{zpI<Chw}ir0^_ny-RTmITRc|T@^SZ6t8&wyF%~iek^LM?k+ODb#hJ~unRC}lD"
    ">ts_@bvX$lX{%Z_Ro|(0LDi+AIK-;%$cCY+yFbg;kH2uJ`^hG+>f#Dt)x{MDRTorQRllqDQPt&ih$KnNLsgGOL0S0aWf3KQI"
    "jcrSlGs5t3QEpRLyo~Ls~Qq)o@$6kTB^}d<v=x>|G%R7MK$F3Z&gDqE;Ev83#zeH?W=06ReP-(j--}IH6&z&==8g*8)wzNsf"
    "H+cSB*ea5UFDEifV|(_o^W&b*UQf-xb&RsLD|_zM#ofnEhF$nfrxUTj;;4lTqEB>f}^+uR3|vbyTOMx~}Tzs_UsvS#=MpV?d"
    "lyovP~IRmV(s&z$O5s(V$Pn(CfZr!G@@)oG~iMRl70zqaZIs?$>4o9g`j0~B9%daC<W9Z6v`VgDT(;hd|U43?^wRh<>ob=6s"
    "`o@}*K-B5M*s{2+QSM@}=r+OvTIjHVOb<V0+RGrKJ?@a{BPIuL-sLo6E%BmBoo~1gm>eW=|t$L>Fd{j?Fe^pN)<W)~pEaCX8"
    "x*86;sw+s(s#{LIqcj!O6Ri!^YpZTm^#qftdYbCiRZmFeu_`&H+f+S4BN#<SOZ7Uc+g824>Pp8~-4PV8syk7=f$GjwPsjvjU"
    "3C}ynX2we^@gguR^3?jd#Ybn{jut|Reu7KJo{pbo9drbFHrrf>g%fiRQ;0b3y!NA2=P`8M8&BZSgLndgNA7RRRiJQslib7i)"
    "ye+J>OCT8Q0XnQT@FdNP*#J)WBE$jT)TQpsofYUsHpp8i<exYK|HjYVcOW4$EG{K1l8u4%M)xh9ey3l)N&Yb2VJhCQ`$t8hq"
    "67l7tO4j7YM_sDYP{8ZFdlu14~Dk(eEA)ljD5)VVFy=&eRs^%HYd<ANF;)VKsSO^tQR-qg4ZwUQbS)Y$&l)|YN4&NJQqHdjq"
    "T2q6SW0tpZ%V{B|Q&+~9G57YjqOE|kEce>wiowYjI+Eub#l1inLp&is~s8>+0qh3V4b5HJ3_f?OMSr1V6(8ym_AsY4DZh}VV"
    "=4a42pz(=@y#6MI=EH42Ml*rN2b#|pZd1)P8Y46_Xm-$iL(@kyi)Mgk0nHH23YuLsnTXp-G?}H+W1BTJ`)JnDn4;N0vxg=#2"
    ")Z@1D(14y(}j5^7j$a@I&y0XJAu{;Y@oG){fyQYb_%UE>=(3luwT*I!+wMF2%Eu-HS8RmIP5%}1nhS>Pq07GI>7#f^8mYm)("
    "Lh|^(Wu3OK?)K%W!yE4bB^En~Emv7MwI}7tTBE4xBvf9<3a~9$efx>>->_*kd@au%~b`u;*~TU~{>A&tR|M6k)I7yujYTDZt"
    "*r`G9?pa_dor%zax46@GuCmE<K$w4ULV&|*KzXl3El(PB4#&|)`gXwmcvS_L>&Fj*7{SN-=8t@8EhgjNMk3#}>~8?DA|vO~*"
    "((?pBD!bRKi;5cacXdTh&!Ew>*!|~7>UCWfP7ag=Fa5%&>I1RMe7avZ5Hcc3y%`qIJ{Q+l$HVql8u)-E67w$*S?838zvqYP="
    "t*Ge2S))x8w`kM!9opY;_Go{>Ia1w2JC1e<?I*O$Xg{M}LHh;mAG9;7$GFh0qTN8-hSx^hf#;#!hUcQ~!Rw&S?T{<K9m1n^U"
    "3guzd+^xm0A3&M5j@&ELEA@r3XfLL;my(Jw3HmQdCV-a**&}|+6Q>7c!W1b`vh+WHvt~y+$VTzxJh_>xG%R^7H%5e3hwJAxr"
    "6%#Zvi(4Zv!_EkCG2?^L0Pbd4OAhcY-VLZtB4OLgx|gH@qWU&Q{5XTRtBuaDVQPbGTJ>p5WHNjnHkt8^LXX+o&sDwBgFjp}K"
    "Gbbe`dI2jy<z(ghjW-2QF$3U@#<ggd#-QgCPR*!<$cjmBM~lZLxOhw`-wxi;J_Iyt!PcL?{0P9E+FomY4d=&(Zxbh7Z0=zPL"
    "^LFXM_8Xb1)6&-dcgU$=QH*|{dK4d~XR$Id3BnFVr9Jv#DHMne|fldY<kJ{XpJg#c)d7gs~2cnO#kIn$$0G;9Gc?5Y87Xx)?"
    "f^dk=4B;4^IYKHn2&a$_2Fo@04+v-Q6C`!`+(Kqc_&jGZK>Ilr`T_iRggf{j2oLZ-5pLi!$DA$T7ZLLJ7s4a_GP-g26@+W}K"
    "fJC7zlxA;)e-LDbGIxv;5QMj;J46ygzupH0-vdV*@o})k}3R<Fo(}<VaA(rGRiIZ19VgH$LJ>DPtbjazht#7{585c_&e5W!{"
    "76o6Z{jpc?1vWW)M80n?)d9a}hidd<02!3kaCelsyE}&klk&bc+bG=zb!|q5FX#kM27HZcXz?1Vt4FaRlG!RuNRtEg@hJgIC"
    "B0ndJ~coh*TXhnhK|N%n$(lT!{5xad|8_~+3Rf-W_L9=Z(#>{S`T5ZyY0@jZD&FyR$_1k8oXJp^1(<t~CH!YzUox<3fm-zEa"
    "-?*IX(&t@Nw=(Z5X?>y#)>~#$xd;N_tfv%1430((a5+R-76<roG9J&!gcA4|WE_3>GwEGny``m_n{#mB}3*9G#C3N2q^59S&"
    "BmB80Sc{W-LfAytMaZV<Q0$?P&_mZl*g=<e1iXMZ?4rvH*xNL^qx<6!y*zqJ^gi!TEELa&0(xKQy`lGwUIxA4g;{-{dCd|1>"
    "^;#!|67HF4f;Q_4fSO}59mAS7tr^v-zD^Yl&B6a%r^TW${Fx1TV{EJ!~^<NEy3gUAdNv8gA{n=oa`~EVsgNMYlzv%z`^8*fv"
    "3X51_K6$pEnEwOyd}gFnz#aj_D%?oQ$6=1}jWX7;G_p!hq>Ax4t3I%*!l>511w~Okny9d6nGHCx-G4w+{@T3EvpLuwDkkS4`"
    "h9%wU?vFpFs(!yKk54Bs(jV;`8Ztxrr@vw-O<hCi6HsT!tb4C|OSFl=D@g(02naKw;X>5^@<2)w*~o;ES$iux&F*uj*y?P6N"
    "Qu!m_C!vUtWXNYMHL&gRsj`B*oAL?hA@(SrBt1U6@V#u&|Okl{q)-gO$^8+SeQy(LC)yC+F`Ui}pcNL6Mn1&doF?BIw7Xysg"
    "i9SX}Om`T4VLHO-8`A+sCF#Vdis=d?c4&?fL&HxCqZXzUj2uiC7`d2EG4e5;VZ_N;W5j+8F=9W)81;Dp+ZbcI#Arf0QW$ZXw"
    "iq!k9QGKkFpFcv!`iZm(E-yQM$E2$+8CX{xITWs>;>aTOiLIiFnh%K`OH3zUobsjoCd@F_?1^v#4Yp3!T9YwZDE|nEQxU*%o"
    "NA(m_1?4Y?{gJ_!F~dj0>10F#e**!?=ps1I9JXJ~3`$_JOgDSq9@arqs$DePQfjmd9AU&c)b2PkE;RvmC}DX73m?{{3_?9)M"
    "fqc&HnkKq^f!d&78!Spnk(W@U_*G<SgU3R7ON!L*Grr*4Ds4m0+0k69ICy6le+9>HftOvG^mOdc^yV<Ik_!6b=U1ryFG6S+x"
    ">Bm0KQ3ua%Ka8SN6VZ3BM&U5*!37%qSbuh!5)i5bx*1)6;`rm}-@Z}H_PVOGe^QJjWY)sj%!>fCkv@vUA;$qgq#K(*akW+lZ"
    "gzm}pIb@|5Oh%a5m`q6qn5<;1Cu>ZpV6R%3d02B${Y$EcS%@`<wy(=mtl9AFlH%_<*1XjcYX`HH>hUZvV=kZOgmWCKKbRfQ^"
    "8)5^k{agRC3r%ZbJ14om_K73VxGb}z&wq02lIC-T+BbQ9%Ih*quRp!3+n~uOgtV)s#wo3ukj8qnAfqMV$KuC5c4M16U^IKcQ"
    "N;PVH@)f)+5XVtOuC0!&SCF!g`JQ80!t@Q#SI9`HUJ`!G7#8U!8fo`3~z7<n4`BHg>}LfW^akUc}-N>n#=utoK-OmZ}~WdDU"
    "NiVeyVl9E%TZ5?Fj<^Nd9Sn+Gg@c#|v^HEdq6sAH4Ff+4Xwz{1An35ymsX~?(xs{s}vVTMH)n>Q@vEt3;0`q<>L7-I8|#R!`"
    "m7GqR-!znheSgf!qU~$AIi{;aK{*5I^vxj9Gn-45svH8UEjSVfZ{3I-~q*)m(zp<%c$uX_2u`FZrh2;-6B`g{0)@3Yd7TfZ$"
    "sba~6Q(a*hVpGGid!DmaA8Q{=CT`UcmZN)aizQ=Rl{cR7`Zkudu8HLw8yCwBHa3=9Y+6|Euwm<aY*^=n%@0;_{rdqM2dhVH8"
    "dyEa334Saa=<Emo|my=N9tJ7IcjmN*aIJ{A_w*ZD|W=gs)RLvSFm1T#eM`>HEBl&E1nx_3COqat8=XA&r7U2*mSW9c>OC@9C"
    "DsGS3PWsSPgg)RUGCJD|VrW)eM^yR&)KE?p=GrYK=`FEB0!P6?-+n>VP#{Kk;h%*W-U2{dEc(mS4|v8pY^Vb+CTJW`cDd8!j"
    "K_JnJ8<>DnAhnFhKqr-4pL^Xa!$Y-U)~U+8i4Z%**yl6A4!Tt0bw-j$O5&6!|xxK-b=EuHD4TMyd~w(ME%726QoHMU*U9c+9"
    "0cVD@uDYm0)mA~ozxiq#j!W*`8EnDbn(#;QS_h-87_8`A^3GAM*d&4e`UE}t+!7jKYf3TZk*Trs*8s$suTG*|y3$Z(3cf{_5"
    "eFpnS?BB3YW1q$T>+;;kevbVHhgTflamZZ1GdSe#i!2U#96oUP#NmWP5yv<VU*PU{DB<{sLs|7Vd+^wCOyW=jx1&Q7+&m99j"
    "?Xx>aD2j{eMxO`=-~K*gMaxN;vf^;#i5HMZ`j8%jRXC*Ho#%1`de1x9?cW;f&N?T<1odM_Q<PRdF}F^WW5y_pbt!Zw*?%y!_"
    "~$(W^tq;xl8UH$M?&&f#b)S;rPhBuEr*4{SS_`zKSDFrJVyNr8yks0q!$S59gYTQvs(>Wj{2O9X~4j%~SUCN!fWv+3Aw9-x*"
    "-)8D*E+{}rB<-QZ7^KXy*pKQm?bE2?X^l)a~Kcb}9k@4d3O%07LmZY`%;k1f@8K2<C6q`Ivw@k`nBD$%9<UA3Ny<PNc|?8RE"
    "Ol6hrMJ>rP^Z`Jz9s@`Bv9H>^Nq*{ds)pehUNAkF86<H_SR;|Y3ziLypnhaO<u4>tv|Eed|auWYlZPgm4RclZqvf`kxTC*8{"
    "5~{V97ng;qwdoT#s<r#NOdnM1!27JJK2H8?@+x^Dc34$TcC5PHxpM5iaw;FnX}_y(|A)w*a-BFJHk9Lrs@rQ3C*&34iS<Ux8"
    "Ld=zz<LaU-2wTsr<@+^uZF}|<!nyM>35VPi(xoZ?U&{CC#l+*42x~m&NA-s<kqg_{u_|iX!ES3+VwBhF0WL(u_G2#+YVXI5v"
    "QvCu~h95`H1yLbJZTW#O0NlQ~Qut-Q`fVkE{P?j%uIMs!e;`2iDvkl>0<mX{VcHRR$dQW2W5Pj<`|XO<cL3Ipw|z?#MUFExZ"
    "wJVou&KP7J9ZE4Lh1-ECXB)uD1LBO;GI4M(}PXUe<EwTHyDa-F7f>y$e?<<KqM@R9X=<#xCK?aIpSh5zmH%IzmrcRyDyclhq"
    "1PUMxdC*`i_bX-pEnmt(Zsx6~37mxQ^S6=d@ytf3gth{_(bx*I#`|_0cK33j$k~ktV3Y{9tE2W4F;z9L4OUjeCyvGYfuFCkE"
    "@*31NI?8jLbFxcV(#RE&p(;L9Uhu9w|515e{)AiQjkqQrX3CrMi1heP<SFif@&(PA6p1utkXGK3Tl~XBd23sF!;JEF-0B`__"
    "Wq!}4NX1p+HFdCT(-R@c8Oi+yu7GRT>igXM|B>P<e#d;HP(445gBZrMyiuc5xYeB?@0^Qd6p02Q>ydHEGX%z4%bdExmTUC&*"
    "i}Do3!t_t~xe1y$0KC)yaFR<Gj%O0@Z2fScmQVTh&XIRi|4ye;f$>;VSA(xWlJ-yJJ&zmOJI=UX;&h;(yZY*NyUvQXVM(tEv"
    "3-yYg$LGnb2BTbwJe%C9%h<*M=<T)=M`<u~IL`O0rG2EO%_?=We7>np!Qo3gyB!(1iHhC*iGSvDG0&Na3lvJ2Uz@_SNktNcE"
    "vAiG!ofJ2Zy5;sKNTfT!f`%?a5c5b{We_2%ira<)1Ts!_M#~?-n)@9Yp1ysGLu4gM>f^=@Jf=BvA{!Il8T0vaixt>+Q!(0W="
    "UCO^yka|%5>4n&!u1BO5`G812%2Sr&gy%n0@bb#GwnS;`Nd>RtvlAz*&&~s3r-Juq6=a;V^QeM1cHx~jVi@YZ7gdnsaKC4WL"
    "sm<xAa4^>M32aZ8=NJE!=Nc&g6^xpIjNvkQ9+xAF%k!D8q%B*eHGX=&gJdgu?oB@HwRiF&z%aqzSBE*NPQk525i=^ojWwnrx"
    "ncuk=^G>A&@VL4|ruD-<{YKng17f$584WRnX-;6=-Sill9+Kz|(%Om{-Bznb$3eIU=nYh@3++SQA-qD4$GoNEr}&MP55fo;@"
    "}@qH)E73dYRji|o7{-3syr6Zx2r)yH)8VnPK|x$Ij7Gd8)V*_`uW&E7DN57tQ{{h>Hj0dwA9&9UYd6s$RjOV(Ml-6c(2vwIA"
    "c!J4zQWL+jw!AdZvg1xlQVK_*=vI^r|>R&%9Ojd}23Ulnv_Xp8YVgAS;dDDG?D9`A>iCz92_`?vAD5>y+hmCK_7+-te+^h?2"
    "6@Gsa*{|<~3OO{r?-h~v{g(ISb9il@-AZv4Ryss^KmH4m%chi8VOiuMQQnl#_R1R~?J94Heg3d+Wvs%VstTJYqNhT7ekgyip"
    "wuGrp7w(Zx#frUBau#5a)~V>+o`f`JE6iFZLoR28f~yyw<g!Us<2)pW{C9o(oBVoC-NLo>g9=}^MKuLzLO@2@?4k0XR~Xzt-"
    "=<&-{LUQUqhdlI5f$p*$(wSZ{e(oY*wCy`$HAB*`z!#Y=4|bw5r`BWtBFo`a7aDvsa-@%jD^!TVXmxYuzc4*30AFfM$5KGN9"
    "ESdlh7f)X~vHk24v(sj$P@vxz>hWzY`?Y^P6CM-Qr3;V6x0(&$r#V~!*vP&nqOk2%USmZy}@Y0sS3FBs@$6zF~7fwnDJ??5}"
    "3^4A17O3U(j+92@K11E>4n(#npS;-$1poz>;!XwRH%YmK~yym3*G>IIkBTd_JG=Dfr@?A+zXt<N(Hl1|Oed~v#c#uOsZ*yY2"
    "w>iouIiGOUPhB2Ln6JtHQuT=)a&Em$54-7%>OL?Wrqe_wMrm&RkKD}D44H{6kx5a4xkZ{k2|4RAK}g8Cl8M8U)Z^Ct#N05=B"
    "q+(nP<vF}XF0I5?GzKAG<7d~HF=e@HDf^SRdq8bW<E?5-Xvo#sBV_SUt_(3B+E_JEiU*oP+dtjet6$9bH^XrQOQ%!a`T%xtN"
    "c+ErblvG{Ny+l<aoj1ul3Y;*Wgb*c3#IX^}MBFB<xll-Wr43)6z2JynQC2CV}`DWr_P~M)qph>mQbV6^6o*EPKh1<onsdixr"
    "VYoJ2Hi`tG+y%ywCd>4VPRy6{}JJs5WQ%j)vA$;rfGi8o@2vLpXpR{{T7`dzqF{jUCaq`5ym^IxPfL~9Now>9spOPAb9WS3;"
    "ZGN4(uV;Rt_oVE;TR{Pehdep4$S_UG<fw~r^)?boaMViZV7IEA9m;BMV{`IYU^LN(&;aWdTS_TYDN4B%{$M#_wxnU&3S4zuP"
    "4a<PA>-WmiFo+o1O&JynSkkhR?lD2LYRxjB**bX{>h^W1C$d|$dS2^+FeNRUC#BKb*3oP^(dz9~v&d*;@qN;=3<!%xB^nPr6"
    "f6UpmAp&%tOcb#OIlW0SOzrvG3uY^h+TMk|1Ma6NogKwZa=BZx^DeTV(0DKrSfpk(AX_QdoRUe?7U0ehdGOYDvjECmt^){N?"
    "-EqgeI4GlSFG?oA=H$9&*+%xt}-%yWMT@e4W1B!_X4aFA5ozV&`M=a$HHZJ>BY;91gL|qjNq@Ecv?}$yH4L`o^|(ZG7>@)_L"
    "##lGr8raPz(_17yAHsVWQOw?x?zmGQ;>xqrS}LdtVPVwcpLv`1hUVsc1-uH7<wBio+WABIqKpjDI|E^an<NoTH&rDZ^~(Whk"
    "~CLh{okGCluO1@>bWr?!F{i9?VAS+$RN6UaP2^Rzj7nfX9*VGWZ<QXBdG8}SmP2}ayVu2Q0Mi8-Uynb5_BAJlg{I3S7{9g^p"
    "ug3os`?1UWi@v*th~48!>$gN%*3`(F8qx+*AGhM0$k>dK!ibugo|E^vo|E_4{c(CNr$k^%u}h(QdFQBUh+V1;-Jfbh_ovpBz"
    "^h>-Oy9F+#-yHS$)bXw+2CEX!MkSbgl6l6u<OfG*!6|};{^0L{<Cx`&3~~=dwXx^qp)>pFOhnSf)_)M#CKVR?aQ;r1$6!TxQ"
    "?>-;p_FA-T0%vpBkbr&5in!FH;?p7twz)gnwR+i`$Vgd)WJz$1dY1-CGT0deqNr;~nF@*dU$yQ;KA$#I4^_?6L~<sA!1Ex=!"
    "&D4P+|`c$dvm0-oM6ezy_BF5^6%JCYglSHm^%e>B?_?`j!{UG@t-m3v#yBiZart0~Z>*yS+3mUHrdD#SuVjtOn&VRbp27y;x"
    "R=9(S3RcVM_j_>z`tDF8)qAa`>JC^)+-VA;AxVY@eGzhyb692N};rbC?n<MLABAWZdRM%^dHS3;)-Ny-GXwEDHv1=lEt)*|-"
    "fGgOFNT!d^CN(Yk_q8l91+e7rjQk<g%r1$%WgvEa%3n^U>ry+~KO`NyCdU$03`Fc!k6XW`NTzS_SN8m2V$ne2lVNg|5&W&82"
    "l}rpwGwZ*#^d4**Ozx0Lj$pEI)0z-m}D>uv4qSwLKeI#osm>UfT_wgU63`XVHA`1joW+60NLPvNJr~NlYX>ruIY_<HbK_$HG"
    "Pb>36`QgLf-2A($q__V*Mdpjg@~jvwt<5mrPpQA}|uB?Iehunq5}jEyzSNL#U}~TQW6m%Ui$*Z5fDNvw7X309*VV>tWXryB1"
    "z`m`LsPycK?;#O#_KMu{2MINmxE`pOeaNHHSRjIXcUdb+bqCl!;oVXwbA@YZih%QiX7fM&btW%y?OmPB@m_q2e1EiAcY=4Ab"
    "rv@D&{f|rVBnH1NU^;^=ikNu?(zZBBezeH=khgz2X(yZRG3}`k_Nr3w;Y1zrXd7kxK64^D;jBGL`Eqj@2!AoAVuW!qMW{$jz"
    "!!o5yR$IvQ=^mIibV<t&RV_Hwgx%g}mI2L}`54fwx4BF*)^AB<_k7bbAPkQmmI2Kw3yG?~rP#HUkqCZBYcGySUwd&W^N)WE`"
    "StIAH0Mp`@>=~Ly%EJY1N0e-K!*{g{ji+Vept@y*dV~!D0`BV7!an{t%lg2XcNVmpHj4c>5|^R<eld0!9CSwp!%D4oHw2Sk("
    "wMt$d(?jfvheTyI<GDm-R29CXjvEK<rx2iR!qreoG>gAZ;LGm(0xiQ_5)B(M39`WwQf5Ya)}3z<@CMVtpqs0xnsWjO>WSgO("
    "MyEK%0HKZTY7vWa9)@}hQTPS-|B$2ASHtKE_ul^{8)yp&vCJb$u&OCr1VY;Bb(iB;Y!FTS?9y6b@{iR}I`LZu<H`$LhX*fn?"
    "+uVmu!TZ&!7*43r^YKUD2J9$%eG(|#+e`aa8(0$MlyN;?l@(3{UjOUX55hVL#uPzzR1-*KFyeDcbX<4>p8PKez)tBl)7_YPp"
    "#CYTLn!0J4U|9Bi$kQq#Go+|Bf5pGD%d;y2f@ZlN&2m4Qy*D*`Z)!Gr)NJ&q*|GGuxj#g=$V^jYgos^^@$)tl$qdn&$EC<nT"
    "4^@@)HSB9h%stjYyC)Oh}JBITDBM(wl-`XF-}q>IB#=Ww(6QTI+{rgCfnp9hUDixJ&k0BXw7!3W!tT0yOCzQM#Ln4HUi0?MR"
    "uHM!73gxIYu0xBN@rH?)}lce*6)qA0rtPs7S_AB)g@<NXC+uogPfrUWMI?YyJ~~DQQ`$ss*L0VSB^&h8;Eg)*f@Kw=}D_B1S"
    "*K^JgS8L~HEF>%`V#UDC2Js|EfjVwY(c30R6`H>Oucc9RT?vVm!RpxeE_Y=jXsdp~IQeu$Z~qB%EO=B#MWjaqYB>3XMC#Qs|"
    "SOGJa`wDzp$v}P%7FF~`4VU>uj4AU*5Uel~zi5OQ@G>epxM6-xaMaw#-USH3>j$34dANB)PJy)3Q4bhriS<80ih)Dw0ZA3C5"
    "qd}y(j9Pk&)EYymspyz7t>~CBof$UMZ1KQc)-piWy?=#&_OXS$)%MRmwixO-CBU&+tS$vk-GXT&^N-a;>jcsflOe55BbgyFc"
    "^Q2<b)RrqtwU3aU3WTPB}l${OXOvzIB(u$rx0esqX<lFq)b07+q{YOx2Klgqe`~yQMdH`mZq=DORkT??*3ZX-S5P1nRm&0E4"
    "fSXV3F`{hQw~U%;n(8ZFQ-m@0`!x^0s`%oq1zKS{un8Z^a+k5Cpgz2=JtI-o?+G7qZT+*tB@?AP5r=BNN}c6=%_|_otK*ne6"
    "if+2`eD&9Y05zO)6Ey*aOc$cgV(_3x9GKIvo~Q=)8md3~}B#F#!@3V~%nv(BT%WP%W}>s#uYdy8a-h~`?WS_Wc&9#xu$l!oa"
    "XE)mHX7)eBP&v<{^`z5hIPb5v&YuM#w90^#8-E1B>YkD0wtv`gTnd9Z`VGk&KxVZD!t^Fgr-p&4&UGL^@^+>r}JyPybe1M>R"
    "!23F{zi#~(>$fDb%VBWyzOCPq$ZmyK5!~MQWOd1$43IT$9vwhK>=rcj-8yl7H-@R>klTplRuZZHkl3xam1C@d*lkeMR}G5#s"
    "*x+6aqB1K41F87m_tWd-fb9XCLQH^^7`Aa9<SP5Ug#y0to(bDv!i8*`1U*7o7=KZ2zs5Ev;1xUEq2`HZ)RoWyBs`)3W-0+w>"
    "o$Vy~k&=d^DtE_s6v46$Z%4<^XqJ&a8+OjwCT2r6uz+5M$lzSKl%q?Djab3<$eFwJZaMjSL$JL+ZmaK-QD_ygyB3KJUq;wnR"
    "hho|#BAAxJd2za=HZH9)qIeiNkM_xHZ^@x0~<Y8x{F(nL<{50S_j<EWeuHOqi78BYV6?emra%}yoDfG|k|3}{we>sB@$VYkY"
    "`GN4&7(aax5%$(UG8P|$D){P#BMNh*7PGie}FuXnKdmlK?pYOazo&iUtts^oyuKZuwEfZP>G|LVRs~fh^>@BBRacmjT>?>m#"
    "5O&X$ECXb<`}f8&5W5%K5^C<B8HqFU+CR~~uC?wf6fc)I{V^`xzXq}b?(e>=08Z3-*S0uO1j9VTJYkpDP#7U%GSo&O8JEbiX"
    ")Va6W6@)P=ox^p@117fJIzL^OLCzFy7X6uLr&h@KJ))7?~AOw$$dJMT6A;K5Hu_NXqGj)ucT&Q$%tKZ!TmUhWSTUzhT|bJ84"
    "oh2t{F2TVg7?={)1*=Q?uGuvw^GGz>S#xD@BP&#!Bb?k7&59h>T#^#IQ;1&%+$^)J9luq*-qiG44E)F&mj7S~Fa8P8e*o#*l"
    "%w{+>-=8(){!t7sxpFKLaeI}MtJ4P9fD)od6yOwY!BmeOqT6uY-JOzF9AbqT`mos9gYrdlAfyZ<16v#A#Rk46$0mfJ&~%>Jj"
    "AC|K5t*xk`j?G2E9|9uim^7l#X-C5lo$1)I;7yQYS;g_Y3JDunA`qeU^*&%Nk(CpNbCx--K7umfvX!h|UI)Y&b!w#A`1<jm-"
    "X2X(YK(qBs>(=j@ZTecbo(Pi%Jq9#;OG{0HX8NgdR-UK`tB))Ln%UY;g0NfRWEs$``e+$2?AfsAh{+R;-;$BJMo<=Zf1FwdH"
    "2X?l#u;pM`$9%L644;8+a+lB>{td2>qjObIf<-7bte|ziVMwZ`Yw_a3T#fi3!AqhGTM<u8a!<OYVc6{quJ*y17sO)$+xB_J0"
    "jiXmxxBkD$2Mco2TiPf!N<??SG%L--8#~i|@mh?8WzBA}QQ}!#P}=QcT_!CwCccb^C*nW}^?yhOg58C12L<YsT}qev+(Z@~o"
    "#l{;Sc?k^gAqY4UxTy9|FURBb}+K0aMmo@F3*pFT=|TinJ>$zimguI{O}_yf=M@}jOkBz9l8JUmH~WJ;1J-PcKc$0gN!Sz1C"
    "$0TU4Uq(k1sBx`+}*L$pa3LiaxzwgtMtnKC4Y~2qBN!IwAXJ{icddtX+K6XD=^-9$cqmM|YWgsS>K{Kw)2hfb`WcP=Wu=_(%"
    "m}G#WV+JTQPdjAJX$KMmI;?Cqzoi%t-H1D!?8|Cmo@QOfAJ+es7Ppkf@Z69-B3YL{@<b<|K@iViej-n>3<%@4cgr=c-;&7WB"
    "p|>u0ABQGPx$op)#;=xDjo-9MUgQ{5ym7%v%jCYkfA&k9U&&~I*~RDW8LO!+_0r)nY~0Ud^!@f<TV%BqogA8wu|CcvJrWN?b"
    "IxJcwM(O6B`Qp(;s06N3(+?Om-+T*`dhrRu+b$t6A>bu!oquj)K{hypn?1l{_5Wq%3(FxJe0PzphSF1ne41BI5}1q#`mI%lw"
    "CyWvg0H+-cS+Y1U!?bKkm;#RuKT_l4=PVIK$aSaagS=T3+@amjz=mk6FZ>9P3UVL6xdME=kFMt|mm%2<35<+*sDVSfdY?0>}"
    "nYG(40i?mmHF(r{jf{4jeLo#`4h{{sWOhxY}l5y5&Oh0wIhD`Rl-Rif*%*5exWUf{@L`3|hx-+M~g=V#>_9YE5Gz)Sz+$}9M"
    "LsJr&zJD{+_m4&>8XLQ$uXa-UYTI~}^P+XFs_cmIPuU^i*uO+HEJb@KHNS)!U$2tZQLmEL$UILzYVXzT8dM}-HnOXolB^k>q"
    "5jP6d892I<RuOoh?%i5Lt~k-F(iih?lwwAD+KEk$)9zy?aBwUNiNB{EP%_?iL%B2N47t2tJe~zV|y^A7<LIgTDvE0%T7myWM"
    "2dl36g!vKK?j@l#Cacvr}|x!m+65|M)}re_-rJiv"
)

_INIT_LOCK = threading.Lock()
_LOADED = False
_CHAR_TRANS: dict[int, str] = {}
_PHRASES: dict[str, str] = {}
_CHECK_CHARS: frozenset[str] = frozenset()
_PHRASE_TRIGGERS: frozenset[str] = frozenset()
_TRIGGER_TO_PHRASES: dict[str, tuple[str, ...]] = {}


def _ensure_loaded() -> None:
    global _LOADED, _CHAR_TRANS, _PHRASES, _CHECK_CHARS, _PHRASE_TRIGGERS, _TRIGGER_TO_PHRASES
    if _LOADED:
        return
    with _INIT_LOCK:
        if _LOADED:
            return
        raw = zlib.decompress(base64.b85decode(_DATA_B85)).decode("utf-8")
        first_nl = raw.index("\n")
        char_pairs = raw[:first_nl]
        char_map = {char_pairs[i]: char_pairs[i + 1] for i in range(0, len(char_pairs), 2)}
        phrases: dict[str, str] = {}
        for line in raw[first_nl + 1 :].split("\n"):
            if line:
                k, v = line.split("\t", 1)
                phrases[k] = v

        trad_chars = frozenset(char_map)
        trig_map: dict[str, list[str]] = {}
        for phrase in sorted(phrases, key=len, reverse=True):
            trig = None
            for ch in phrase:
                if ch in trad_chars:
                    trig = ch
                    break
            if trig is None:
                for ch in phrase:
                    if ch not in _COMMON_SIMP:
                        trig = ch
                        break
            if trig is None:
                trig = phrase[-1]
            trig_map.setdefault(trig, []).append(phrase)

        _CHAR_TRANS = str.maketrans(char_map)
        _PHRASES = phrases
        _TRIGGER_TO_PHRASES = {k: tuple(v) for k, v in trig_map.items()}
        _PHRASE_TRIGGERS = frozenset(trig_map)
        _CHECK_CHARS = trad_chars | _PHRASE_TRIGGERS
        _LOADED = True


def t2s(text: str) -> str:
    """将繁体中文按 OpenCC t2s 规则转为简体中文（ASCII 与纯简体文本走零拷贝快路径）。"""
    if not text or text.isascii():
        return text
    if not _LOADED:
        _ensure_loaded()
    if _CHECK_CHARS.isdisjoint(text):
        return text

    hit_trigs = _PHRASE_TRIGGERS.intersection(text)
    if hit_trigs:
        matched: list[str] | None = None
        for trig in hit_trigs:
            for phrase in _TRIGGER_TO_PHRASES[trig]:
                if phrase in text:
                    if matched is None:
                        matched = []
                    matched.append(phrase)
        if matched is not None:
            by_first: dict[str, list[str]] = {}
            for phrase in matched:
                by_first.setdefault(phrase[0], []).append(phrase)
            for lst in by_first.values():
                if len(lst) > 1:
                    lst.sort(key=len, reverse=True)
            out: list[str] = []
            i = 0
            n = len(text)
            plain_start = 0
            while i < n:
                cands = by_first.get(text[i])
                if cands is not None:
                    hit = None
                    for phrase in cands:
                        if text.startswith(phrase, i):
                            hit = phrase
                            break
                    if hit is not None:
                        if i > plain_start:
                            out.append(text[plain_start:i].translate(_CHAR_TRANS))
                        out.append(_PHRASES[hit])
                        i += len(hit)
                        plain_start = i
                        continue
                i += 1
            if plain_start < n:
                out.append(text[plain_start:].translate(_CHAR_TRANS))
            return "".join(out)

    return text.translate(_CHAR_TRANS)


__all__ = ["t2s"]
