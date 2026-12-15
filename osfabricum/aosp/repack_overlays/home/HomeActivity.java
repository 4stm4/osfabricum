package org.osfabricum.lite.home;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.os.Bundle;
import android.widget.ArrayAdapter;
import android.widget.ListView;
import android.widget.Toast;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

public final class HomeActivity extends Activity {
    private ListView list;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        list = new ListView(this);
        setContentView(list);
    }

    @Override
    protected void onResume() {
        super.onResume();
        PackageManager packages = getPackageManager();
        Intent launcher = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
        List<ResolveInfo> apps = new ArrayList<>(packages.queryIntentActivities(launcher, 0));
        Collections.sort(apps, new ResolveInfo.DisplayNameComparator(packages));
        List<String> names = new ArrayList<>(apps.size());
        for (ResolveInfo app : apps) {
            names.add(app.loadLabel(packages).toString());
        }

        list.setAdapter(new ArrayAdapter<>(this, android.R.layout.simple_list_item_1, names));
        list.setOnItemClickListener((parent, view, position, id) -> {
            ResolveInfo app = apps.get(position);
            Intent intent = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
                    .setClassName(app.activityInfo.packageName, app.activityInfo.name)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED);
            try {
                startActivity(intent);
            } catch (ActivityNotFoundException | SecurityException error) {
                Toast.makeText(this, "App unavailable", Toast.LENGTH_SHORT).show();
            }
        });
    }
}
